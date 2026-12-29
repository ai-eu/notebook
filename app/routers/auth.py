import logging
import secrets
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import (
    attach_groq_key,
    clear_login_failures,
    client_ip,
    create_session,
    delete_other_session,
    describe_user_agent,
    get_auth_cookie_options,
    delete_session,
    list_user_sessions,
    login_rate_limited,
    login_with_google,
    record_login_failure,
)
from app.config import settings
from app.database import get_db
from app.services import google_oauth
from app.templates import templates
from app.auth import require_user
from app.models import User

router = APIRouter(prefix="/api/auth", tags=["auth"])

STATE_COOKIE = "google_oauth_state"
STATE_TTL_SECONDS = 600
LOGIN_URL = "/api/auth/login"


def _login_redirect(error: str) -> RedirectResponse:
    return RedirectResponse(f"{LOGIN_URL}?error={quote(error)}", status_code=303)


@router.get("/login", response_class=HTMLResponse, name="login")
async def login_page(request: Request, error: str | None = None):
    return templates.TemplateResponse(
        request,
        "login.html",
        {"error": error, "google_enabled": google_oauth.is_configured()},
    )


@router.get("/google/start")
async def google_start(request: Request):
    if not google_oauth.is_configured():
        raise HTTPException(
            status_code=503,
            detail="Google sign-in is not configured on this server.",
        )
    if login_rate_limited(client_ip(request)):
        raise HTTPException(
            status_code=429, detail="Too many sign-in attempts. Try again in a minute."
        )

    state = secrets.token_urlsafe(32)
    response = RedirectResponse(google_oauth.authorize_url(state), status_code=302)
    options = get_auth_cookie_options(request)
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        secure=options["secure"],
        samesite="lax",
        path="/",
    )
    return response


@router.get("/google/callback")
async def google_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    if error:
        return _login_redirect(f"Google sign-in was cancelled ({error}).")

    cookie_state = request.cookies.get(STATE_COOKIE)
    if not code or not state or not cookie_state:
        raise HTTPException(
            status_code=400, detail="Sign-in state is missing. Please start again."
        )
    if not secrets.compare_digest(state, cookie_state):
        logging.warning("Google sign-in state mismatch")
        raise HTTPException(
            status_code=400, detail="Sign-in state mismatch. Please start again."
        )

    ip = client_ip(request)
    try:
        profile = await google_oauth.fetch_profile(code)
    except google_oauth.GoogleAuthError as exc:
        record_login_failure(ip)
        logging.warning("Google sign-in failed: %s", exc)
        return _login_redirect(str(exc))

    user, error_text = await login_with_google(db, profile)
    if not user:
        record_login_failure(ip)
        return _login_redirect(error_text or "Could not sign you in.")

    clear_login_failures(ip)
    session_id = await create_session(
        db, user.id, ip=ip, user_agent=request.headers.get("user-agent")
    )
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        settings.session_cookie_name, session_id, **get_auth_cookie_options(request)
    )
    response.delete_cookie(STATE_COOKIE, path="/")
    return response


@router.get("/logout")
async def logout(request: Request, db: AsyncSession = Depends(get_db)):
    session_id = request.cookies.get(settings.session_cookie_name)
    if session_id:
        await delete_session(db, session_id)
    response = RedirectResponse(LOGIN_URL, status_code=303)
    response.delete_cookie(settings.session_cookie_name)
    return response


@router.post("/groq-key")
async def save_groq_key(
    payload: dict = Body(...),
    user: User = Depends(require_user),
    db: AsyncSession = Depends(get_db),
):
    error = await attach_groq_key(db, user, str(payload.get("key") or ""))
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=400)
    return {"ok": True}


@router.get("/sessions")
async def sessions_list(request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    """List active device sessions of the current user, newest first."""
    current = request.cookies.get(settings.session_cookie_name)
    items = [
        {
            "id": s.id,
            "current": s.id == current,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "ip_address": s.ip_address,
            "device": describe_user_agent(s.user_agent),
        }
        for s in await list_user_sessions(db, user.id)
    ]
    return {"sessions": items}


@router.delete("/sessions/{session_id}")
async def session_delete(session_id: str, request: Request, user: User = Depends(require_user), db: AsyncSession = Depends(get_db)):
    """Revoke (log out) one device session of the current user."""
    deleted = await delete_other_session(db, user.id, session_id)
    if not deleted:
        return {"ok": False, "error": "No such active session."}
    return {"ok": True}
