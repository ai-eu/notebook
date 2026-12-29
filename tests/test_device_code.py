import asyncio

import httpx
from app.main import app
from conftest import sign_in

KEY = "gsk_" + "b" * 52


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def test_device_code_endpoints_are_gone():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            started = await client.post("/api/auth/device/code")
            assert started.status_code == 404
            revoked = await client.post("/api/auth/device/revoke-code")
            assert revoked.status_code == 404

    asyncio.run(scenario())


def test_sessions_list_and_revocation():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            async with _client() as other:
                await sign_in(other, KEY)

                listing = await client.get("/api/auth/sessions")
                sessions = listing.json()["sessions"]
                assert len(sessions) == 2
                assert any(s["current"] for s in sessions)
                other_session = next(s for s in sessions if not s["current"])
                assert all(s.get("device") for s in sessions)

                deleted = await client.delete(
                    "/api/auth/sessions/" + other_session["id"]
                )
                assert deleted.status_code == 200

                after = await other.get("/api/recordings")
                assert after.status_code in (303, 401)

                missing = await client.delete("/api/auth/sessions/nope")
                assert missing.json()["ok"] is False

    asyncio.run(scenario())
