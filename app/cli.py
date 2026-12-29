import argparse
import asyncio
import sys
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from app.config import settings
from app.database import init_db, AsyncSessionLocal
from app.models import Recording, RemoteCleanup, User
from app.auth import delete_user_sessions
from app.services.groq import is_groq_key_format, mask_key, validate_key
from app.services.transcriber import transcription_provider
from app.services.storage import archive, cache, telegram
from app.services.storage.artifacts import ensure_artifacts
from app.services.storage.cache import cache_stats
from app.utils import resolve_recording_path, user_data_dir, safe_delete


async def ensure_tables():
    await init_db()


async def add_user(label: str, key: str, verify: bool = True):
    await ensure_tables()
    key = key.strip()
    if not is_groq_key_format(key):
        print("That does not look like a Groq API key (expected gsk_...).")
        return
    async with AsyncSessionLocal() as db:
        existing = await db.execute(select(User).where(User.groq_key == key))
        if existing.scalar_one_or_none():
            print("This key is already registered.")
            return
        user = User(groq_key=key, label=label, last_verified_at=datetime.now(timezone.utc))
        db.add(user)
        await db.commit()
        await db.refresh(user)
        print(f"Created user {user.id}: {label} ({mask_key(key)})")
        if verify:
            await _check_and_store(db, user, await validate_key(key))


async def list_users():
    await ensure_tables()
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).order_by(User.created_at))
        for u in result.scalars():
            key = mask_key(u.groq_key) if u.groq_key else "-"
            account = u.email or (f"google:{u.google_sub}" if u.google_sub else "-")
            print(f"{u.id}\t{u.label or '-'}\t{account}\tkey={key}\tvalid={u.key_valid}\t{u.created_at}\t{u.last_seen_at}")


async def rebind_key(user_id: int, new_key: str):
    await ensure_tables()
    new_key = new_key.strip()
    if not is_groq_key_format(new_key):
        print("That does not look like a Groq API key (expected gsk_...).")
        return
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        if not user:
            print(f"User {user_id} not found.")
            return
        taken = await db.execute(select(User).where(User.groq_key == new_key, User.id != user_id))
        if taken.scalar_one_or_none():
            print("This key is already registered to another user.")
            return
        user.groq_key = new_key
        user.key_valid = True
        user.last_verified_at = datetime.now(timezone.utc)
        if user.label is None or user.label.startswith("gsk_"):
            # Auto-generated labels mirror the key, so refresh them on rotation.
            user.label = mask_key(new_key)
        await db.commit()
        # Old sessions must not survive a key rotation.
        await delete_user_sessions(db, user_id)
        print(f"User {user_id} now uses {mask_key(new_key)}; previous sessions revoked.")


async def delete_user(user_id: int, purge_files: bool = False):
    await ensure_tables()
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        if not user:
            print(f"User {user_id} not found.")
            return
        recording_ids = list(
            (
                await db.execute(
                    select(Recording.recording_id).where(Recording.user_id == user_id)
                )
            ).scalars()
        )
    # Queue channel messages before the cascade removes StoredFile rows.
    for recording_id in recording_ids:
        await archive.enqueue_remote_cleanup(recording_id)
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        if user:
            await db.delete(user)
            await db.commit()
    await archive.process_remote_cleanup(limit=500)
    folder = user_data_dir(user_id)
    if purge_files:
        safe_delete(folder)
        print(f"Deleted user {user_id} and the files in {folder}.")
    else:
        print(f"Deleted user {user_id}. Files in {folder} were kept (use --purge-files to remove them).")


async def verify_key(user_id: int):
    await ensure_tables()
    async with AsyncSessionLocal() as db:
        user = await db.get(User, user_id)
        if not user:
            print(f"User {user_id} not found.")
            return
        if not user.groq_key:
            print(f"User {user_id} has no Groq key.")
            return
        await _check_and_store(db, user, await validate_key(user.groq_key))


async def verify_translation_key():
    """Check the shared Google key, or report that translation goes to Groq."""
    if not settings.gemini_api_key:
        print("GEMINI_API_KEY is not set: translation uses Groq with the user's key.")
        return

    url = f"{settings.gemini_base_url.rstrip('/')}/models"
    try:
        async with httpx.AsyncClient(timeout=settings.groq_validation_timeout) as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {settings.gemini_api_key}"}
            )
    except httpx.HTTPError as exc:
        print(f"Gemini is unreachable: {exc}")
        return

    if response.status_code in (401, 403):
        print(f"Gemini rejected the key (HTTP {response.status_code}).")
        return
    if response.status_code != 200:
        print(f"Gemini answered HTTP {response.status_code}: {response.text[:200]}")
        return

    try:
        models = [str(m.get("id")) for m in response.json().get("data", [])]
    except (AttributeError, TypeError, ValueError):
        models = []
    print(f"Gemini key is valid; translation uses {settings.gemini_model}.")
    # The listing prefixes every id with "models/", the chat call wants the bare name.
    listed = {model.removeprefix("models/") for model in models}
    if listed and settings.gemini_model not in listed:
        print(f"Warning: {settings.gemini_model} is not listed for this key.")
        print("Available flash models:", ", ".join(sorted(m for m in listed if "flash" in m)))


async def verify_transcription_key():
    """Check the shared OpenRouter key, or report that transcription goes to Groq."""
    provider = transcription_provider()
    if provider != "openrouter":
        print(
            f"Transcription uses Groq ({settings.whisper_model}) with the user's key. "
            "Set TRANSCRIPTION_PROVIDER=openrouter to switch."
        )
        return
    if not settings.openrouter_api_key:
        print("TRANSCRIPTION_PROVIDER=openrouter, but OPENROUTER_API_KEY is empty.")
        return

    url = f"{settings.openrouter_base_url.rstrip('/')}/key"
    try:
        async with httpx.AsyncClient(timeout=settings.groq_validation_timeout) as client:
            response = await client.get(
                url, headers={"Authorization": f"Bearer {settings.openrouter_api_key}"}
            )
    except httpx.HTTPError as exc:
        print(f"OpenRouter is unreachable: {exc}")
        return

    if response.status_code in (401, 403):
        print(f"OpenRouter rejected the key (HTTP {response.status_code}).")
        return
    if response.status_code != 200:
        print(f"OpenRouter answered HTTP {response.status_code}: {response.text[:200]}")
        return

    try:
        info = (response.json() or {}).get("data") or {}
    except (AttributeError, TypeError, ValueError):
        info = {}

    print(
        f"OpenRouter key is valid; transcription uses "
        f"{settings.openrouter_transcription_model}."
    )
    if info.get("limit") is None:
        print("This key has no spend limit.")
    elif info.get("limit_remaining") is not None:
        print(f"Remaining spend limit: ${info['limit_remaining']} of ${info['limit']}.")
    if info.get("usage") is not None:
        print(f"Used so far: ${info['usage']}.")


async def _check_and_store(db, user: User, status: str) -> None:
    if status == "invalid":
        user.key_valid = False
    elif status in ("valid", "throttled"):
        user.key_valid = True
        user.last_verified_at = datetime.now(timezone.utc)
    await db.commit()
    print(f"User {user.id} ({user.label or '-'}): Groq key check — {status}")


def _human_mb(size: int) -> str:
    return f"{size / (1024 * 1024):.1f} MB"


async def tg_discover():
    await ensure_tables()
    if not settings.telegram_bot_token:
        print("Set TELEGRAM_BOT_TOKEN in .env first (get one from @BotFather).")
        return
    try:
        chats = await telegram.discover_chats()
    except telegram.TelegramError as exc:
        print(f"Telegram error: {exc}")
        return
    if not chats:
        print("The bot has not seen any chat yet.")
        print("Create the private channel, add the bot as an administrator, post anything in the")
        print("channel and run this command again.")
        return
    print("Chats seen by the bot (channel ids start with -100):")
    for chat in chats:
        print(f"  {chat['id']}\t{chat['type']}\t{chat['title'] or '-'}")


async def tg_status():
    await ensure_tables()
    print(f"TELEGRAM_ENABLED: {settings.telegram_enabled}")
    print(f"TELEGRAM_BOT_TOKEN: {telegram.mask_token(settings.telegram_bot_token)}")
    print(f"TELEGRAM_CHAT_ID: {settings.telegram_chat_id or '-'}")
    if settings.telegram_bot_token:
        try:
            me = await telegram.get_me()
            print(f"Bot: @{me.get('username')} ({me.get('id')})")
        except telegram.TelegramError as exc:
            print(f"Bot check failed: {exc}")
    summary = await archive.status_summary()
    states = ", ".join(f"{state}={count}" for state, count in sorted(summary["states"].items()))
    print(f"Recordings: {summary['recordings']} ({states or 'none'})")
    print(f"Files in the channel: {summary['files']} ({_human_mb(summary['bytes_remote'])})")
    cache = cache_stats()
    print(f"Audio cache: {cache['files']} file(s) ({_human_mb(cache['bytes'])}, limit {settings.cache_max_mb} MB)")
    retention_days = settings.effective_local_retention_days
    retention = f"{retention_days} day(s)" if retention_days >= 0 else "disabled"
    print(f"Local file retention: {retention}")
    if telegram.is_configured():
        pending = await archive.pending_recordings()
        print(f"Audio waiting to be archived: {len(pending)}")
        pending_text = await archive.pending_artifact_recordings()
        print(f"Artifacts waiting to be archived: {len(pending_text)}")


async def tg_backfill(limit: int | None = None):
    await ensure_tables()
    if not telegram.is_configured():
        print("Telegram is not configured: set TELEGRAM_ENABLED=true, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return
    pending = await archive.pending_recordings(limit)
    if not pending:
        print("Nothing to archive.")
        return
    print(f"Archiving {len(pending)} recording(s)...")
    failed = 0
    for recording_id in pending:
        try:
            result = await archive.archive_recording(recording_id)
        except (telegram.TelegramError, OSError, ValueError) as exc:
            failed += 1
            print(f"{recording_id}: failed — {exc}")
            continue
        print(
            f"{recording_id}: {result['uploaded']} file(s) uploaded, "
            f"{result['parts']} audio part(s)"
        )
    print(f"Done. Failed: {failed}")


async def tg_verify(recording_id: str | None = None, repair: bool = True):
    await ensure_tables()
    if not telegram.is_configured():
        print("Telegram is not configured: set TELEGRAM_ENABLED=true, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return
    targets = [recording_id] if recording_id else await archive.archived_recordings()
    if not targets:
        print("No archived recordings.")
        return
    problems: list[str] = []
    for target in targets:
        problems.extend(await archive.verify_recording(target, repair=repair))
    if problems:
        print(f"{len(problems)} problem(s):")
        for problem in problems:
            print(f"  {problem}")
        return
    print(f"All files of {len(targets)} recording(s) are readable.")


async def tg_restore(recording_id: str, force: bool = False):
    await ensure_tables()
    if not telegram.is_configured():
        print("Telegram is not configured: set TELEGRAM_ENABLED=true, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return
    try:
        path, downloaded = await archive.restore_recording(recording_id, force=force)
    except (telegram.TelegramError, OSError, ValueError) as exc:
        print(f"Restore failed: {exc}")
        return
    if downloaded:
        print(f"Restored {recording_id} to {path}")
    else:
        print(f"Local copy already exists: {path} (use --force to download it again)")


async def tg_cleanup(dry_run: bool = False):
    await ensure_tables()
    retention = settings.effective_local_retention_days
    if retention < 0:
        print("LOCAL_RETENTION_DAYS is negative, so local files are never dropped.")
        return
    result = await archive.cleanup_local_audio(dry_run=dry_run)
    verb = "Would drop" if dry_run else "Dropped"
    print(f"{verb} {result['removed']} local audio file(s), {_human_mb(result['freed_bytes'])}")
    cache_result = await cache.cleanup_cache()
    print(f"Cache: {cache_result['removed']} file(s) removed, {_human_mb(cache_result['freed_bytes'])}")


async def storage_status():
    await tg_status()


async def storage_backfill(
    limit: int | None = None,
    dry_run: bool = False,
    evict: bool = True,
):
    await ensure_tables()
    if not telegram.is_configured():
        print("Telegram is not configured: set TELEGRAM_ENABLED=true, TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
        return

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(Recording)
                .where(Recording.status == "done")
                .order_by(Recording.created_at)
            )
        ).scalars().all()

    if limit:
        rows = rows[:limit]

    uploaded = 0
    evicted = 0
    skipped = 0
    failed = 0
    for recording in rows:
        folder = resolve_recording_path(recording.folder_path)
        has_audio = (folder / "audio.mp3").exists()
        if dry_run:
            print(
                f"{recording.recording_id}: audio={'yes' if has_audio else 'no'} "
                f"verified={'yes' if recording.archive_verified_at else 'no'} "
                f"state={recording.storage_state or 'local'}"
            )
            continue

        try:
            async with AsyncSessionLocal() as db:
                current = (
                    await db.execute(
                        select(Recording).where(
                            Recording.recording_id == recording.recording_id
                        )
                    )
                ).scalar_one_or_none()
                if current is None:
                    skipped += 1
                    continue
                await ensure_artifacts(db, current)

            if has_audio:
                await archive.archive_recording(recording.recording_id)
            else:
                await archive.archive_artifacts(recording.recording_id)
            uploaded += 1

            if evict:
                result = await archive.evict_local_files(recording.recording_id)
                if result["removed"]:
                    evicted += 1
        except (telegram.TelegramError, OSError, ValueError) as exc:
            failed += 1
            print(f"{recording.recording_id}: failed — {exc}")

    if dry_run:
        print(f"Dry run: {len(rows)} recording(s) inspected; nothing changed.")
    else:
        print(
            f"Backfill done: archived={uploaded}, evicted={evicted}, "
            f"skipped={skipped}, failed={failed}"
        )


async def storage_orphans(retry: bool = False):
    await ensure_tables()
    if retry:
        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(RemoteCleanup).where(
                        RemoteCleanup.status == "manual"
                    )
                )
            ).scalars().all()
            for row in rows:
                row.status = "pending"
            await db.commit()
        summary = await archive.process_remote_cleanup(limit=200)
        print(
            f"Retried: deleted={summary['deleted']}, failed={summary['failed']}, "
            f"manual={summary['manual']}"
        )

    orphans = await archive.list_remote_orphans()
    if not orphans:
        print("No orphaned messages.")
        return
    print(f"{len(orphans)} message(s) require manual deletion in the channel:")
    for row in orphans:
        print(
            f"  recording={row.recording_id} chat={row.chat_id or '-'} "
            f"message={row.message_id} attempts={row.attempts} error={row.last_error or '-'}"
        )


def main():
    # Windows consoles often use a legacy code page that cannot print chat titles
    # or user labels, which are usually Cyrillic here.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="User management and Telegram archive")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add-user", help="Register a user with their Groq API key")
    p_add.add_argument("label")
    p_add.add_argument("--key", required=True, help="Groq API key (gsk_...)")
    p_add.add_argument("--no-verify", action="store_true", help="Skip the Groq API check")

    sub.add_parser("list-users", help="List users")

    p_rebind = sub.add_parser("rebind-key", help="Replace a user's Groq key, keeping their recordings")
    p_rebind.add_argument("user_id", type=int)
    p_rebind.add_argument("new_key")

    p_delete = sub.add_parser("delete-user", help="Delete a user and their recordings")
    p_delete.add_argument("user_id", type=int)
    p_delete.add_argument("--purge-files", action="store_true", help="Also delete the user's files")

    p_verify = sub.add_parser("verify-key", help="Check a user's Groq key against the API")
    p_verify.add_argument("user_id", type=int)

    sub.add_parser(
        "verify-translation-key",
        help="Check the shared Gemini key (or report that translation uses Groq)",
    )

    sub.add_parser(
        "verify-transcription-key",
        help="Check the shared OpenRouter key (or report that transcription uses Groq)",
    )

    sub.add_parser("tg-discover", help="List the chats the bot has seen, to find the channel id")

    sub.add_parser("tg-status", help="Show the Telegram archive configuration and counters")

    p_backfill = sub.add_parser("tg-backfill", help="Upload recordings that are not archived yet")
    p_backfill.add_argument("--limit", type=int, default=None, help="Stop after this many recordings")

    p_tg_verify = sub.add_parser("tg-verify", help="Check the archived files and refresh expired file ids")
    p_tg_verify.add_argument("recording_id", nargs="?", default=None)
    p_tg_verify.add_argument("--no-repair", action="store_true", help="Only report problems")

    p_restore = sub.add_parser("tg-restore", help="Download a recording back from the channel")
    p_restore.add_argument("recording_id")
    p_restore.add_argument("--force", action="store_true", help="Overwrite an existing local copy")

    p_cleanup = sub.add_parser("tg-cleanup", help="Drop local audio that is already in the channel")
    p_cleanup.add_argument("--dry-run", action="store_true", help="Only report what would be dropped")

    sub.add_parser("storage-status", help="Show Telegram-first storage status")
    p_sb = sub.add_parser(
        "storage-backfill",
        help="Import legacy artifacts, archive everything and optionally evict local files",
    )
    p_sb.add_argument("--limit", type=int, default=None, help="Stop after this many recordings")
    p_sb.add_argument("--dry-run", action="store_true", help="Only report what would be done")
    p_sb.add_argument(
        "--no-evict",
        action="store_true",
        help="Upload but keep local files (useful for a staged rollout)",
    )

    p_sv = sub.add_parser("storage-verify", help="Check archived files and refresh expired file ids")
    p_sv.add_argument("recording_id", nargs="?", default=None)
    p_sv.add_argument("--no-repair", action="store_true", help="Only report problems")

    p_sr = sub.add_parser("storage-restore", help="Download a recording back from the channel")
    p_sr.add_argument("recording_id")
    p_sr.add_argument("--force", action="store_true", help="Overwrite an existing local copy")

    p_so = sub.add_parser("storage-orphans", help="List or retry messages Telegram refused to delete")
    p_so.add_argument("--retry", action="store_true", help="Retry manual entries once")

    args = parser.parse_args()
    if args.cmd == "add-user":
        asyncio.run(add_user(args.label, args.key, verify=not args.no_verify))
    elif args.cmd == "list-users":
        asyncio.run(list_users())
    elif args.cmd == "rebind-key":
        asyncio.run(rebind_key(args.user_id, args.new_key))
    elif args.cmd == "delete-user":
        asyncio.run(delete_user(args.user_id, purge_files=args.purge_files))
    elif args.cmd == "verify-key":
        asyncio.run(verify_key(args.user_id))
    elif args.cmd == "verify-translation-key":
        asyncio.run(verify_translation_key())
    elif args.cmd == "verify-transcription-key":
        asyncio.run(verify_transcription_key())
    elif args.cmd == "tg-discover":
        asyncio.run(tg_discover())
    elif args.cmd == "tg-status":
        asyncio.run(tg_status())
    elif args.cmd == "tg-backfill":
        asyncio.run(tg_backfill(args.limit))
    elif args.cmd == "tg-verify":
        asyncio.run(tg_verify(args.recording_id, repair=not args.no_repair))
    elif args.cmd == "tg-restore":
        asyncio.run(tg_restore(args.recording_id, force=args.force))
    elif args.cmd == "tg-cleanup":
        asyncio.run(tg_cleanup(dry_run=args.dry_run))
    elif args.cmd == "storage-status":
        asyncio.run(storage_status())
    elif args.cmd == "storage-backfill":
        asyncio.run(
            storage_backfill(
                args.limit, dry_run=args.dry_run, evict=not args.no_evict
            )
        )
    elif args.cmd == "storage-verify":
        asyncio.run(tg_verify(args.recording_id, repair=not args.no_repair))
    elif args.cmd == "storage-restore":
        asyncio.run(tg_restore(args.recording_id, force=args.force))
    elif args.cmd == "storage-orphans":
        asyncio.run(storage_orphans(retry=args.retry))


if __name__ == "__main__":
    main()
