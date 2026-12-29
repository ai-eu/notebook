import asyncio
from urllib.parse import parse_qs, urlparse

import pytest

from app.config import settings
from app.services import google_oauth


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeClient:
    responses = []
    requests = []

    def __init__(self, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, data=None, **kwargs):
        FakeClient.requests.append(("post", url, data))
        return FakeClient.responses.pop(0)

    async def get(self, url, headers=None, **kwargs):
        FakeClient.requests.append(("get", url, headers))
        return FakeClient.responses.pop(0)


def test_authorize_url_carries_client_redirect_and_state(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_redirect_uri", "http://test/callback")
    url = google_oauth.authorize_url("state-1")
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    assert parsed.netloc == "accounts.google.com"
    assert params["client_id"] == ["client-id"]
    assert params["redirect_uri"] == ["http://test/callback"]
    assert params["state"] == ["state-1"]
    assert params["scope"] == ["openid email profile"]


def test_fetch_profile_exchanges_the_code_and_reads_userinfo(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_client_secret", "client-secret")
    FakeClient.responses = [
        FakeResponse(200, {"access_token": "token-1"}),
        FakeResponse(200, {"sub": "sub-1", "email": "alice@example.com"}),
    ]
    FakeClient.requests = []
    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeClient)

    profile = asyncio.run(google_oauth.fetch_profile("code-1"))
    assert profile["sub"] == "sub-1"
    method, url, data = FakeClient.requests[0]
    assert method == "post"
    assert url == google_oauth.TOKEN_URL
    assert data["code"] == "code-1"
    assert data["grant_type"] == "authorization_code"
    method, url, headers = FakeClient.requests[1]
    assert method == "get"
    assert url == google_oauth.USERINFO_URL
    assert headers["Authorization"] == "Bearer token-1"


def test_fetch_profile_raises_on_token_and_userinfo_errors(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_client_secret", "client-secret")
    monkeypatch.setattr(google_oauth.httpx, "AsyncClient", FakeClient)

    FakeClient.responses = [FakeResponse(400, {"error": "invalid_grant"})]
    FakeClient.requests = []
    with pytest.raises(google_oauth.GoogleAuthError):
        asyncio.run(google_oauth.fetch_profile("bad"))

    FakeClient.responses = [
        FakeResponse(200, {"access_token": "token-1"}),
        FakeResponse(200, {"email": "alice@example.com"}),
    ]
    FakeClient.requests = []
    with pytest.raises(google_oauth.GoogleAuthError):
        asyncio.run(google_oauth.fetch_profile("code-1"))
