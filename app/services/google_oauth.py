import logging
from urllib.parse import urlencode

import httpx

from app.config import settings

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
SCOPE = "openid email profile"
TIMEOUT_SECONDS = 15.0


class GoogleAuthError(Exception):
    pass


def is_configured() -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


def authorize_url(state: str) -> str:
    params = {
        "client_id": settings.google_client_id or "",
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        "prompt": "select_account",
        "access_type": "online",
    }
    return f"{AUTHORIZE_URL}?{urlencode(params)}"


async def fetch_profile(code: str) -> dict:
    token = await _exchange_code(code)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.get(
                USERINFO_URL, headers={"Authorization": f"Bearer {token}"}
            )
    except httpx.HTTPError as exc:
        logging.warning("Google userinfo request failed: %s", exc)
        raise GoogleAuthError("Could not reach Google. Please try again.") from exc

    if response.status_code != 200:
        logging.warning(
            "Google userinfo answered HTTP %s: %s", response.status_code, response.text[:200]
        )
        raise GoogleAuthError("Google did not confirm the account. Please try again.")

    try:
        profile = response.json()
    except ValueError as exc:
        raise GoogleAuthError("Google returned an unreadable answer.") from exc
    if not isinstance(profile, dict) or not profile.get("sub"):
        raise GoogleAuthError("Google did not return an account id.")
    return profile


async def _exchange_code(code: str) -> str:
    payload = {
        "code": code,
        "client_id": settings.google_client_id or "",
        "client_secret": settings.google_client_secret or "",
        "redirect_uri": settings.google_redirect_uri,
        "grant_type": "authorization_code",
    }
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS) as client:
            response = await client.post(TOKEN_URL, data=payload)
    except httpx.HTTPError as exc:
        logging.warning("Google token request failed: %s", exc)
        raise GoogleAuthError("Could not reach Google. Please try again.") from exc

    if response.status_code != 200:
        logging.warning(
            "Google token endpoint answered HTTP %s: %s",
            response.status_code,
            response.text[:200],
        )
        raise GoogleAuthError("Google rejected the sign-in. Please try again.")

    try:
        token = (response.json() or {}).get("access_token")
    except ValueError as exc:
        raise GoogleAuthError("Google returned an unreadable answer.") from exc
    if not token:
        raise GoogleAuthError("Google did not return an access token.")
    return token
