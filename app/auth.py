import secrets
import time
from datetime import datetime, timedelta, timezone
from fastapi import Request, HTTPException, status, Depends
from sqlalchemy import select, delete as sa_delete, update as sa_update
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.config import settings
from app.models import User, Recording, Session as UserSession
from app.services.groq import is_groq_key_format, mask_key, validate_key


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Failed login attempts per client IP, used to slow down key guessing.
# In-memory: counters reset on restart and are not shared between processes.
_login_failures: dict[str, list[float]] = {}


def _recent_failures(ip: str) -> list[float]:
    now = time.monotonic()
    recent = [t for t in _login_failures.get(ip, []) if now - t < settings.login_rate_limit_window_seconds]
    if recent:
        _login_failures[ip] = recent
    else:
        _login_failures.pop(ip, None)
    return recent


def client_ip(request: Request) -> str | None:
    """Client address, honouring proxy headers only when they are explicitly trusted."""
    if settings.trust_proxy_headers:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
        real_ip = request.headers.get("x-real-ip")
        if real_ip:
            return real_ip.strip()
    return request.client.host if request.client else None


def login_rate_limited(ip: str | None) -> bool:
    if not ip:
        return False
    return len(_recent_failures(ip)) >= settings.login_rate_limit_attempts


def record_login_failure(ip: str | None) -> None:
    if not ip:
        return
    _login_failures.setdefault(ip, []).append(time.monotonic())


def clear_login_failures(ip: str | None) -> None:
    if ip:
        _login_failures.pop(ip, None)


def email_allowed(email: str | None) -> bool:
    allowed = {value.strip().lower() for value in settings.allowed_emails.split(",") if value.strip()}
    if not allowed:
        return True
    return bool(email and email.strip().lower() in allowed)


async def login_with_google(db: AsyncSession, profile: dict) -> tuple[User | None, str | None]:
    sub = str(profile.get("sub") or "").strip()
    if not sub:
        return None, "Google did not return an account id."

    email = (profile.get("email") or "").strip().lower() or None
    name = (profile.get("name") or "").strip() or None
    picture = (profile.get("picture") or "").strip() or None

    if not email_allowed(email):
        return None, "This account is not allowed to use this app."

    user = (
        await db.execute(select(User).where(User.google_sub == sub))
    ).scalar_one_or_none()

    if user is None:
        if not settings.allow_self_registration:
            return None, "Registration is closed. Ask the administrator to add your account."
        user = User(
            google_sub=sub,
            email=email,
            name=name,
            picture=picture,
            label=name or email,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)
        return user, None

    user.email = email or user.email
    user.name = name or user.name
    user.picture = picture or user.picture
    if not user.label:
        user.label = name or email
    user.last_seen_at = _now()
    await db.commit()
    return user, None


async def attach_groq_key(db: AsyncSession, user: User, raw_key: str) -> str | None:
    key = (raw_key or "").strip()
    if not is_groq_key_format(key):
        return "That does not look like a Groq API key (expected gsk_...)."

    owner = (
        await db.execute(select(User).where(User.groq_key == key))
    ).scalar_one_or_none()

    if owner is not None and owner.id != user.id:
        if owner.google_sub is not None:
            return "This Groq API key is already attached to another account."
        await _merge_legacy_user(db, user, owner, key)
        return None

    if not settings.mock_transcription:
        result = await validate_key(key)
        if result == "invalid":
            return "Groq rejected this API key."
        if result == "unreachable":
            return "Could not verify the key with Groq. Please try again."
    else:
        result = "valid"

    user.groq_key = key
    user.key_valid = True
    if result in ("valid", "throttled"):
        user.last_verified_at = _now()
    if not user.label:
        user.label = mask_key(key)
    await db.commit()
    return None


async def _merge_legacy_user(db: AsyncSession, user: User, legacy: User, key: str) -> None:
    legacy_valid = legacy.key_valid
    legacy_verified = legacy.last_verified_at
    legacy_label = legacy.label
    await db.execute(
        sa_update(Recording)
        .where(Recording.user_id == legacy.id)
        .values(user_id=user.id)
    )
    await db.execute(sa_delete(UserSession).where(UserSession.user_id == legacy.id))
    await db.flush()
    await db.delete(legacy)
    await db.flush()

    user.groq_key = key
    user.key_valid = bool(legacy_valid)
    user.last_verified_at = legacy_verified
    if not user.label:
        user.label = legacy_label
    await db.commit()


async def list_user_sessions(db: AsyncSession, user_id: int) -> list[UserSession]:
    """Active (non-expired) sessions of the user, newest first."""
    result = await db.execute(
        select(UserSession)
        .where(UserSession.user_id == user_id, UserSession.expires_at > _now())
        .order_by(UserSession.created_at.desc())
    )
    return list(result.scalars())


async def delete_other_session(db: AsyncSession, user_id: int, session_id: str) -> bool:
    """Revoke one device session of this user. Returns True if it was deleted."""
    result = await db.execute(
        sa_delete(UserSession).where(
            UserSession.id == session_id, UserSession.user_id == user_id
        )
    )
    await db.commit()
    return result.rowcount > 0


def describe_user_agent(user_agent: str | None) -> str:
    """Human-readable device description parsed from a User-Agent header."""
    if not user_agent:
        return "Unknown device"
    ua = user_agent

    # Device kind / OS, roughly in order of specificity.
    os_name = None
    if "iPhone" in ua:
        os_name = "iPhone"
    elif "iPad" in ua:
        os_name = "iPad"
    elif "Android" in ua:
        os_name = "Android"
        # Most Android browsers put the device model in the first parentheses.
        if "(" in ua:
            part = ua.split("(", 1)[1].split(")", 1)[0]
            tokens = [t for t in part.split("; ") if "Android" not in t and "Linux" not in t
                      and not t.startswith("Build") and t.strip() not in ("wv", "K")]
            if tokens:
                os_name = f"Android ({tokens[0].strip()})"
    elif "Windows" in ua:
        os_name = "Windows"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        os_name = "Mac"
    elif "CrOS" in ua:
        os_name = "ChromeOS"
    elif "Linux" in ua:
        os_name = "Linux"

    # Browser.
    browser = None
    for marker, name in [
        ("Edg/", "Edge"), ("OPR/", "Opera"), ("Chrome/", "Chrome"),
        ("Firefox/", "Firefox"), ("Safari/", "Safari"),
    ]:
        if marker in ua:
            browser = name
            break
    if browser is None and "iPhone" not in ua and "iPad" not in ua:
        return os_name or "Unknown device"
    if browser is None:
        return os_name or "Mobile browser"

    return f"{os_name or 'Unknown OS'} · {browser}" if os_name else browser


async def create_session(
    db: AsyncSession, user_id: int, ip: str | None = None, user_agent: str | None = None
) -> str:
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(days=settings.session_expire_days)
    db.add(UserSession(
        id=token,
        user_id=user_id,
        expires_at=expires,
        ip_address=ip,
        user_agent=(user_agent or "")[:300],
    ))
    await db.commit()
    return token


async def get_session_user(request: Request, db: AsyncSession) -> User | None:
    session_id = request.cookies.get(settings.session_cookie_name)
    if not session_id:
        return None
    result = await db.execute(
        select(UserSession, User)
        .join(User)
        .where(
            UserSession.id == session_id,
            UserSession.expires_at > _now(),
        )
    )
    row = result.first()
    if not row:
        return None
    return row.User


async def delete_session(db: AsyncSession, session_id: str) -> None:
    await db.execute(sa_delete(UserSession).where(UserSession.id == session_id))
    await db.commit()


async def delete_user_sessions(db: AsyncSession, user_id: int) -> None:
    await db.execute(sa_delete(UserSession).where(UserSession.user_id == user_id))
    await db.commit()


def get_auth_cookie_options(request: Request | None = None) -> dict:
    secure = settings.session_cookie_secure
    if request is not None:
        # A `Secure` cookie is silently dropped by browsers on plain HTTP, which
        # locks devices out when the app is served without TLS (e.g. LAN access).
        # Behind a trusted proxy nginx sets x-forwarded-proto; honour it.
        if settings.trust_proxy_headers:
            proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
            secure = secure and proto == "https"
        elif request.url.scheme != "https":
            secure = False
    return {
        "httponly": True,
        "secure": secure,
        "samesite": settings.session_cookie_samesite,
        "path": "/",
        "max_age": settings.session_expire_days * 86400,
    }


async def require_user(request: Request, db: AsyncSession = Depends(get_db)) -> User:
    user = await get_session_user(request, db)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return user
