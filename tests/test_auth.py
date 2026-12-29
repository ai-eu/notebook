import asyncio

from sqlalchemy import select
from starlette.requests import Request

from app.auth import (
    attach_groq_key,
    clear_login_failures,
    client_ip,
    email_allowed,
    login_rate_limited,
    login_with_google,
    record_login_failure,
)
from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Recording, Session, User
from app.services import groq
from conftest import FakeAsyncClient, FakeResponse

KEY = "gsk_" + "a" * 52


def _profile(sub="google-1", email="alice@example.com", name="Alice"):
    return {"sub": sub, "email": email, "name": name, "picture": "https://example.com/a.png"}


async def _add_legacy_user(db, key: str = KEY, label: str = "Alice") -> User:
    user = User(groq_key=key, label=label)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


def test_google_login_registers_a_new_user():
    async def scenario():
        async with AsyncSessionLocal() as db:
            user, error = await login_with_google(db, _profile())
            assert error is None
            assert user.google_sub == "google-1"
            assert user.email == "alice@example.com"
            assert user.name == "Alice"
            assert user.label == "Alice"
            assert user.groq_key is None

    asyncio.run(scenario())


def test_second_google_login_reuses_the_same_user():
    async def scenario():
        async with AsyncSessionLocal() as db:
            first, _ = await login_with_google(db, _profile())
            second, _ = await login_with_google(db, _profile(name="Alice B."))
            assert first.id == second.id
            assert second.name == "Alice B."
            assert len((await db.execute(select(User))).scalars().all()) == 1

    asyncio.run(scenario())


def test_google_login_rejects_missing_sub():
    async def scenario():
        async with AsyncSessionLocal() as db:
            user, error = await login_with_google(db, {"email": "alice@example.com"})
            assert user is None
            assert "account id" in error
            assert (await db.execute(select(User))).scalars().all() == []

    asyncio.run(scenario())


def test_google_registration_can_be_closed(monkeypatch):
    monkeypatch.setattr(settings, "allow_self_registration", False)

    async def scenario():
        async with AsyncSessionLocal() as db:
            user, error = await login_with_google(db, _profile())
            assert user is None
            assert "closed" in error

    asyncio.run(scenario())


def test_known_google_user_can_sign_in_when_registration_is_off(monkeypatch):
    async def scenario():
        async with AsyncSessionLocal() as db:
            await login_with_google(db, _profile())
        monkeypatch.setattr(settings, "allow_self_registration", False)
        async with AsyncSessionLocal() as db:
            user, error = await login_with_google(db, _profile())
            assert error is None
            assert user.email == "alice@example.com"

    asyncio.run(scenario())


def test_email_allow_list_blocks_other_accounts(monkeypatch):
    monkeypatch.setattr(settings, "allowed_emails", "Alice@Example.com, bob@example.com")
    assert email_allowed("alice@example.com")
    assert email_allowed("bob@example.com")
    assert not email_allowed("carol@example.com")
    assert not email_allowed(None)

    async def scenario():
        async with AsyncSessionLocal() as db:
            user, error = await login_with_google(db, _profile(email="carol@example.com"))
            assert user is None
            assert "not allowed" in error

    asyncio.run(scenario())


def test_attaching_a_new_key_to_a_google_user(monkeypatch):
    monkeypatch.setattr(settings, "mock_transcription", False)

    async def fake_validate(key):
        return "valid"

    monkeypatch.setattr("app.auth.validate_key", fake_validate)

    async def scenario():
        async with AsyncSessionLocal() as db:
            user, _ = await login_with_google(db, _profile())
            error = await attach_groq_key(db, user, KEY)
            assert error is None
            await db.refresh(user)
            assert user.groq_key == KEY
            assert user.key_valid is True
            assert user.last_verified_at is not None

    asyncio.run(scenario())


def test_attaching_rejects_bad_or_rejected_keys(monkeypatch):
    monkeypatch.setattr(settings, "mock_transcription", False)

    async def fake_validate(key):
        return "invalid"

    monkeypatch.setattr("app.auth.validate_key", fake_validate)

    async def scenario():
        async with AsyncSessionLocal() as db:
            user, _ = await login_with_google(db, _profile())
            bad = await attach_groq_key(db, user, "invitation-key")
            assert "gsk_" in bad
            rejected = await attach_groq_key(db, user, KEY)
            assert "rejected" in rejected
            await db.refresh(user)
            assert user.groq_key is None

    asyncio.run(scenario())


def test_attaching_old_key_moves_recordings_to_the_google_account():
    async def scenario():
        async with AsyncSessionLocal() as db:
            legacy = await _add_legacy_user(db)
            db.add(
                Recording(
                    user_id=legacy.id,
                    recording_id="rec-legacy",
                    folder_path=f"{legacy.id}/rec-legacy",
                    original_filename="old.m4a",
                    status="done",
                )
            )
            db.add(Session(id="old-session", user_id=legacy.id, expires_at=legacy.created_at))
            await db.commit()
            legacy_id = legacy.id

            user, _ = await login_with_google(db, _profile())
            error = await attach_groq_key(db, user, f"  {KEY}  ")
            assert error is None
            await db.refresh(user)
            assert user.groq_key == KEY
            assert user.key_valid is True

            assert await db.get(User, legacy_id) is None
            recording = (
                await db.execute(select(Recording).where(Recording.recording_id == "rec-legacy"))
            ).scalar_one()
            assert recording.user_id == user.id
            assert await db.get(Session, "old-session") is None

    asyncio.run(scenario())


def test_old_key_cannot_be_claimed_by_second_google_account():
    async def scenario():
        async with AsyncSessionLocal() as db:
            legacy = await _add_legacy_user(db)
            first, _ = await login_with_google(db, _profile(sub="google-1", email="a@example.com"))
            assert await attach_groq_key(db, first, KEY) is None
            second, _ = await login_with_google(db, _profile(sub="google-2", email="b@example.com"))
            error = await attach_groq_key(db, second, KEY)
            assert "already attached" in error
            assert legacy.id != first.id

    asyncio.run(scenario())


def test_attaching_replaces_the_current_key_without_moving_history(monkeypatch):
    monkeypatch.setattr(settings, "mock_transcription", False)

    async def fake_validate(key):
        return "valid"

    monkeypatch.setattr("app.auth.validate_key", fake_validate)

    async def scenario():
        new_key = "gsk_" + "c" * 52
        async with AsyncSessionLocal() as db:
            user, _ = await login_with_google(db, _profile())
            user.groq_key = KEY
            db.add(
                Recording(
                    user_id=user.id,
                    recording_id="rec-own",
                    folder_path=f"{user.id}/rec-own",
                    original_filename="own.m4a",
                    status="done",
                )
            )
            await db.commit()
            error = await attach_groq_key(db, user, new_key)
            assert error is None
            await db.refresh(user)
            assert user.groq_key == new_key
            owned = (
                await db.execute(select(Recording).where(Recording.recording_id == "rec-own"))
            ).scalar_one()
            assert owned.user_id == user.id

    asyncio.run(scenario())


def test_validate_key_maps_groq_responses(monkeypatch):
    async def check(status_code: int, expected: str):
        fake = FakeAsyncClient(FakeResponse(status_code, {"error": "x"}))
        monkeypatch.setattr(groq.httpx, "AsyncClient", lambda **kwargs: fake)
        assert await groq.validate_key(KEY) == expected
        assert fake.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"

    asyncio.run(check(200, "valid"))
    asyncio.run(check(401, "invalid"))
    asyncio.run(check(403, "invalid"))
    asyncio.run(check(429, "throttled"))
    asyncio.run(check(500, "unreachable"))


def test_validate_key_reports_a_network_failure(monkeypatch):
    class BrokenClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def get(self, url, headers=None, **kwargs):
            raise groq.httpx.ConnectError("no route to host")

    monkeypatch.setattr(groq.httpx, "AsyncClient", BrokenClient)
    assert asyncio.run(groq.validate_key(KEY)) == "unreachable"


def test_rate_limit_counts_failures_per_ip(monkeypatch):
    monkeypatch.setattr(settings, "login_rate_limit_attempts", 3)
    monkeypatch.setattr(settings, "login_rate_limit_window_seconds", 60)
    clear_login_failures("1.2.3.4")

    for _ in range(3):
        assert not login_rate_limited("1.2.3.4")
        record_login_failure("1.2.3.4")

    assert login_rate_limited("1.2.3.4")
    assert not login_rate_limited("5.6.7.8")

    clear_login_failures("1.2.3.4")
    assert not login_rate_limited("1.2.3.4")


def test_rate_limit_ignores_a_missing_ip():
    assert not login_rate_limited(None)
    record_login_failure(None)
    clear_login_failures(None)


def _request(headers: dict | None = None, client: tuple | None = ("10.0.0.1", 1234)) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/auth/login",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
            "client": client,
        }
    )


def test_proxy_headers_are_ignored_by_default(monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", False)
    request = _request({"x-forwarded-for": "1.2.3.4", "x-real-ip": "5.6.7.8"})
    assert client_ip(request) == "10.0.0.1"


def test_proxy_headers_are_used_when_trusted(monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    assert client_ip(_request({"x-forwarded-for": "1.2.3.4, 10.0.0.1"})) == "1.2.3.4"
    assert client_ip(_request({"x-real-ip": "5.6.7.8"})) == "5.6.7.8"
    assert client_ip(_request()) == "10.0.0.1"


def test_client_ip_without_a_peer(monkeypatch):
    monkeypatch.setattr(settings, "trust_proxy_headers", True)
    assert client_ip(_request(client=None)) is None
