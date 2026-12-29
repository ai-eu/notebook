import asyncio

import httpx

from app.config import settings
from app.main import app


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_login_cookie_is_not_secure_on_http(monkeypatch):
    async def fake_profile(code):
        return {"sub": "google-cookie", "email": "alice@example.com", "name": "Alice"}

    monkeypatch.setattr(settings, "session_cookie_secure", True)
    monkeypatch.setattr("app.routers.auth.google_oauth.fetch_profile", fake_profile)

    async def scenario():
        async with _client() as client:
            client.cookies.set("google_oauth_state", "state-1")
            response = await client.get(
                "/api/auth/google/callback?code=abc&state=state-1",
                follow_redirects=False,
            )
            assert response.status_code == 303
            cookie = response.headers["set-cookie"].lower()
            assert "secure" not in cookie
            assert "session_id=" in cookie

    asyncio.run(scenario())
