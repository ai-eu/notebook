import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from app.config import settings
from app.database import AsyncSessionLocal
from app.main import app
from conftest import sign_in
from app.models import Recording, User
from app.services.storage import archive

KEY = "gsk_" + "a" * 52


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _signed_in_user_id() -> int:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(User))).scalars().first().id


async def _create_recording(user_id: int, recording_id: str = "rec-1", audio: bytes = b"lecture" * 100):
    """A finished recording that lives where the app expects it (inside DATA_DIR)."""
    folder = settings.data_dir_absolute / str(user_id) / recording_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "audio.mp3").write_bytes(audio)
    (folder / "transcript.json").write_text('{"text": "hi", "segments": []}', encoding="utf-8")
    async with AsyncSessionLocal() as db:
        db.add(
            Recording(
                user_id=user_id,
                recording_id=recording_id,
                folder_path=f"{user_id}/{recording_id}",
                original_filename="lecture.m4a",
                status="done",
            )
        )
        await db.commit()
    return folder


def test_txt_download_appears_only_when_the_file_is_ready():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            folder = await _create_recording(await _signed_in_user_id())
            # Nothing to build a transcript from yet.
            (folder / "transcript.json").unlink()

            pending_page = await client.get("/t/rec-1")
            assert 'id="download-link"' in pending_page.text
            assert 'download-link hidden' in pending_page.text
            assert (await client.get("/api/recordings/rec-1/status")).json()["txt_ready"] is False

            (folder / "formatted.txt").write_text("hi", encoding="utf-8")

            ready_page = await client.get("/t/rec-1")
            assert 'download-link hidden' not in ready_page.text
            assert (await client.get("/api/recordings/rec-1/status")).json()["txt_ready"] is True

    asyncio.run(scenario())


def test_audio_route_pulls_evicted_audio_into_the_cache(monkeypatch, tmp_path, bot_api):
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            user_id = await _signed_in_user_id()
            folder = await _create_recording(user_id)

            await archive.archive_recording("rec-1")
            monkeypatch.setattr(settings, "local_retention_days", 0)
            # Windows keeps the clock in ~15 ms steps: ask for a later "now" so the strict
            # `archived_at < cutoff` comparison is deterministic.
            await archive.cleanup_local_audio(
                now=datetime.now(timezone.utc) + timedelta(seconds=1)
            )
            assert not folder.exists()

            monkeypatch.setattr(settings, "cache_dir", str(tmp_path / "cache"))
            response = await client.get("/api/recordings/rec-1/audio")

            assert response.status_code == 200
            assert response.content == b"lecture" * 100

    asyncio.run(scenario())


def test_login_page_offers_google_sign_in(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_client_secret", "client-secret")

    async def scenario():
        async with _client() as client:
            response = await client.get("/api/auth/login")
            assert response.status_code == 200
            assert "Sign in with Google" in response.text
            assert "/api/auth/google/start" in response.text

    asyncio.run(scenario())


def test_pages_bootstrap_the_color_theme():
    async def scenario():
        async with _client() as client:
            response = await client.get("/api/auth/login")
            assert response.status_code == 200
            assert 'name="theme-color"' in response.text
            assert "window.applyTheme" in response.text

    asyncio.run(scenario())


def test_index_offers_the_theme_toggle():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            response = await client.get("/")
            assert response.status_code == 200
            assert 'id="theme-toggle"' in response.text

    asyncio.run(scenario())


def test_upload_rejects_a_file_over_the_size_limit(monkeypatch):
    async def scenario():
        monkeypatch.setattr(settings, "upload_max_size_mb", 1)
        async with _client() as client:
            await sign_in(client, KEY)
            response = await client.post(
                "/api/upload",
                files={"file": ("big.mp3", b"x" * (1024 * 1024 + 1), "audio/mpeg")},
            )

            assert response.status_code == 413
            async with AsyncSessionLocal() as db:
                assert (await db.execute(select(Recording))).scalars().all() == []

    asyncio.run(scenario())


def test_recordings_are_paginated():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            user_id = await _signed_in_user_id()
            await _create_recording(user_id, "rec-1")
            await _create_recording(user_id, "rec-2")
            await _create_recording(user_id, "rec-3")

            first = await client.get("/api/recordings?limit=2&offset=0")
            assert first.status_code == 200
            assert len(first.json()) == 2
            assert first.headers["X-Has-More"] == "true"

            last = await client.get("/api/recordings?limit=2&offset=2")
            assert last.status_code == 200
            assert len(last.json()) == 1
            assert last.headers["X-Has-More"] == "false"

    asyncio.run(scenario())


def test_recordings_are_filtered_by_a_whole_tag():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            user_id = await _signed_in_user_id()
            await _create_recording(user_id, "rec-1")
            await _create_recording(user_id, "rec-2")
            await _create_recording(user_id, "rec-3")
            await client.put(
                "/api/recordings/rec-1/tags", json={"tags": "bom lecture", "comment": ""}
            )
            await client.put(
                "/api/recordings/rec-2/tags", json={"tags": "lecture-notes", "comment": ""}
            )
            await client.put(
                "/api/recordings/rec-3/tags", json={"tags": "lecture", "comment": ""}
            )

            filtered = await client.get("/api/recordings?tag=lecture")
            ids = {item["recording_id"] for item in filtered.json()}

            assert ids == {"rec-1", "rec-3"}
            assert filtered.headers["X-Has-More"] == "false"

            page = await client.get("/api/recordings?tag=lecture&limit=1&offset=0")
            assert len(page.json()) == 1
            assert page.headers["X-Has-More"] == "true"

    asyncio.run(scenario())


def test_recording_tags_endpoint_lists_every_user_tag():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            user_id = await _signed_in_user_id()
            await _create_recording(user_id, "rec-1")
            await _create_recording(user_id, "rec-2")
            await client.put(
                "/api/recordings/rec-1/tags", json={"tags": "bom lecture", "comment": ""}
            )
            await client.put(
                "/api/recordings/rec-2/tags", json={"tags": "work bom", "comment": ""}
            )

            response = await client.get("/api/recordings/tags")

            assert response.status_code == 200
            assert response.json() == {"tags": ["bom", "lecture", "work"]}

    asyncio.run(scenario())


def test_recordings_require_a_session():
    async def scenario():
        async with _client() as client:
            response = await client.get("/api/recordings")
            assert response.status_code == 401

    asyncio.run(scenario())


def test_index_redirects_to_the_login_page():
    async def scenario():
        async with _client() as client:
            response = await client.get("/")
            assert response.status_code == 303
            assert response.headers["location"] == "/api/auth/login"

    asyncio.run(scenario())


def test_admin_endpoints_are_gone():
    async def scenario():
        async with _client() as client:
            assert (await client.get("/api/admin/recordings")).status_code == 404
            assert (await client.get("/api/admin/recordings/rec-1")).status_code == 404

    asyncio.run(scenario())


def test_google_callback_creates_a_session(monkeypatch):
    async def fake_profile(code):
        return {"sub": "google-1", "email": "alice@example.com", "name": "Alice"}

    monkeypatch.setattr("app.routers.auth.google_oauth.fetch_profile", fake_profile)

    async def scenario():
        async with _client() as client:
            client.cookies.set("google_oauth_state", "state-1")
            response = await client.get(
                "/api/auth/google/callback?code=abc&state=state-1",
                follow_redirects=False,
            )
            assert response.status_code == 303
            assert client.cookies.get(settings.session_cookie_name)

            recordings = await client.get("/api/recordings")
            assert recordings.status_code == 200
            assert recordings.json() == []

            index = await client.get("/")
            assert index.status_code == 200
            assert KEY not in index.text

    asyncio.run(scenario())


def test_groq_key_login_endpoint_is_gone():
    async def scenario():
        async with _client() as client:
            response = await client.post("/api/auth/login", data={"key": KEY})
            assert response.status_code == 405

    asyncio.run(scenario())


def test_google_callback_rejects_state_mismatch():
    async def scenario():
        async with _client() as client:
            client.cookies.set("google_oauth_state", "state-1")
            response = await client.get(
                "/api/auth/google/callback?code=abc&state=other",
                follow_redirects=False,
            )
            assert response.status_code == 400

    asyncio.run(scenario())


def test_groq_key_endpoint_attaches_key_to_google_user():
    async def scenario():
        async with _client() as client:
            await sign_in(client, None, google_sub="google-key", name="Alice")
            response = await client.post("/api/auth/groq-key", json={"key": KEY})
            assert response.status_code == 200
            assert response.json() == {"ok": True}

            index = await client.get("/")
            assert index.status_code == 200
            assert KEY not in index.text
            assert "gsk_...aaaa" in index.text

            bad = await client.post("/api/auth/groq-key", json={"key": "nope"})
            assert bad.status_code == 400
            assert bad.json()["ok"] is False

    asyncio.run(scenario())


def test_google_start_redirects_to_google(monkeypatch):
    monkeypatch.setattr(settings, "google_client_id", "client-id")
    monkeypatch.setattr(settings, "google_client_secret", "client-secret")

    async def scenario():
        async with _client() as client:
            response = await client.get("/api/auth/google/start", follow_redirects=False)
            assert response.status_code == 302
            assert response.headers["location"].startswith("https://accounts.google.com/")
            assert client.cookies.get("google_oauth_state")

    asyncio.run(scenario())


def test_logout_drops_the_session():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            assert (await client.get("/api/recordings")).status_code == 200

            await client.get("/api/auth/logout")
            assert (await client.get("/api/recordings")).status_code == 401

    asyncio.run(scenario())


def test_audio_is_served_locally_while_it_is_still_here(bot_api):
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            await _create_recording(await _signed_in_user_id())

            response = await client.get("/api/recordings/rec-1/audio")

            assert response.status_code == 200
            assert response.content == b"lecture" * 100
            assert bot_api.calls == []

    asyncio.run(scenario())


def test_audio_is_pulled_back_from_the_archive_when_it_is_gone(bot_api):
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            folder = await _create_recording(await _signed_in_user_id())
            await archive.archive_recording("rec-1")
            (folder / "audio.mp3").unlink()

            response = await client.get("/api/recordings/rec-1/audio")

            assert response.status_code == 200
            assert response.content == b"lecture" * 100
            assert "download" in bot_api.calls
            # the download is cached, so a reload does not hit Telegram again
            bot_api.calls.clear()
            assert (await client.get("/api/recordings/rec-1/audio")).status_code == 200
            assert bot_api.calls == []

    asyncio.run(scenario())


def test_audio_answers_503_when_the_archive_cannot_be_reached(bot_api):
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            folder = await _create_recording(await _signed_in_user_id())
            await archive.archive_recording("rec-1")
            (folder / "audio.mp3").unlink()
            bot_api.failures["getFile"] = [(400, {"ok": False, "description": "Bad Request: file is not found"})] * 2
            bot_api.failures["copyMessage"] = [(400, {"ok": False, "description": "Bad Request: not found"})]

            response = await client.get("/api/recordings/rec-1/audio")

            assert response.status_code == 503
            assert "archive" in response.json()["detail"]

    asyncio.run(scenario())


def test_deleting_a_recording_also_deletes_the_channel_copy(bot_api):
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            folder = await _create_recording(await _signed_in_user_id())
            await archive.archive_recording("rec-1")

            response = await client.delete("/api/recordings/rec-1")

            assert response.status_code == 200
            assert bot_api.messages == {}
            assert not folder.exists()
            assert (await client.get("/api/recordings")).json() == []

    asyncio.run(scenario())


def test_recording_tags_and_comment_can_be_updated():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            await _create_recording(await _signed_in_user_id())

            response = await client.put(
                "/api/recordings/rec-1/tags",
                json={"tags": "  lecture   bom   lecture ", "comment": "  first lecture  "},
            )

            assert response.status_code == 200
            assert response.json()["tags"] == "lecture bom"
            assert response.json()["comment"] == "first lecture"

            listing = (await client.get("/api/recordings")).json()
            assert listing[0]["tags"] == "lecture bom"
            assert listing[0]["comment"] == "first lecture"

            cleared = await client.put(
                "/api/recordings/rec-1/tags",
                json={"tags": "", "comment": ""},
            )
            assert cleared.status_code == 200
            assert cleared.json()["tags"] == ""
            assert cleared.json()["comment"] is None

    asyncio.run(scenario())


def test_tags_require_a_session():
    async def scenario():
        async with _client() as client:
            response = await client.put("/api/recordings/rec-1/tags", json={"tags": "x", "comment": ""})
            assert response.status_code == 401

    asyncio.run(scenario())


def test_index_offers_the_tag_filter_bar():
    async def scenario():
        async with _client() as client:
            await sign_in(client, KEY)
            response = await client.get("/")
            assert response.status_code == 200
            assert 'id="tags-filter"' in response.text

    asyncio.run(scenario())
