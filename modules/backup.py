"""Database Backup (one-go mongodump --archive --gzip + 2 GB MTProto upload/download), /restore, and /restart (/update)."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from common import dual_command, esc, is_bot_owner, is_dev
from modules.roleassign import is_hokage

log = logging.getLogger("backup")

IST = timezone(timedelta(hours=5, minutes=30), "IST")
BACKUP_FILE_JSON = config.BACKUP_FILE_JSON
RESTART_STATE_JSON = ".restart_state.json"
BACKUP_HOURS = [0, 6, 12, 18]
# HTTP Bot API limits: 50 MB upload / 20 MB download; MTProto (Pyrogram/Telethon) supports up to 2 GB!
MAX_UPLOAD_BYTES = 48 * 1024 * 1024
PTB_MAX_DOWNLOAD_BYTES = 19 * 1024 * 1024
MTPROTO_MAX_BYTES = 2000 * 1024 * 1024
MTPROTO_SESSION_DIR = str(config.BASE_DIR / "backup")
_MTPROTO_LOCK = asyncio.Lock()

COMMANDS = [
    ("backup", "Create & upload one-go mongodump backup (up to 2 GB via MTProto)"),
    ("restore", "Restore MongoDB backup from file or channel (up to 2 GB)"),
    ("restart", "Restart the bot (use '/restart pull' to git pull first)"),
]


def _mtproto_backend() -> str | None:
    """Detect available MTProto library (Pyrogram or Telethon) when API_ID + API_HASH + BOT_TOKEN exist."""
    if not (config.API_ID and config.API_HASH and config.BOT_TOKEN):
        return None
    if importlib.util.find_spec("pyrogram") is not None:
        return "pyrogram"
    if importlib.util.find_spec("telethon") is not None:
        return "telethon"
    return None


def _is_backup_filename(fname: str | None) -> bool:
    low = (fname or "").lower()
    return low.endswith((".archive.gz", ".gz", ".zip"))


def _fmt_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def _split_file(file_path: str, chunk_size: int = MAX_UPLOAD_BYTES) -> list[str]:
    """Split an archive into <= chunk_size numbered parts (.001, .002, ...) only as fallback when MTProto is unavailable."""
    size = os.path.getsize(file_path)
    if size <= chunk_size:
        return [file_path]
    parts: list[str] = []
    idx = 1
    with open(file_path, "rb") as src:
        while True:
            buf = src.read(chunk_size)
            if not buf:
                break
            part_path = f"{file_path}.{idx:03d}"
            with open(part_path, "wb") as dst:
                dst.write(buf)
            parts.append(part_path)
            idx += 1
    return parts


def backup_db(db_name: str, path: str) -> tuple[str | None, int, str | None]:
    """Dump the entire MongoDB database in one go via `mongodump --archive=<file>.archive.gz --gzip`.

    Produces ONE single compressed archive file directly (no intermediate folder/zip pass).
    Returns `(archive_path, total_bytes, error_msg)`.
    """
    if not shutil.which("mongodump"):
        return None, 0, "mongodump binary not found in PATH"
    try:
        parent = os.path.dirname(path) or "."
        os.makedirs(parent, exist_ok=True)
        archive_path = f"{path}.archive.gz"
        with suppress(OSError):
            os.remove(archive_path)

        result = subprocess.run(
            [
                "mongodump",
                "--uri",
                config.MONGODB_URI,
                "--db",
                db_name,
                f"--archive={archive_path}",
                "--gzip",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None, 0, f"Backup failed: {result.stderr.strip()}"
        if not os.path.exists(archive_path):
            return None, 0, "Backup failed: mongodump did not produce an archive file"

        return archive_path, os.path.getsize(archive_path), None
    except Exception as e:
        return None, 0, f"Backup error: {e}"


def restore_db(archive_path: str) -> str:
    """Restore a one-go `.archive.gz` mongodump archive or legacy `.zip` backup via `mongorestore`."""
    if not shutil.which("mongorestore"):
        return "❌ mongorestore binary not found in PATH"
    try:
        low = archive_path.lower()
        if low.endswith(".gz") or low.endswith(".archive"):
            cmd = ["mongorestore", "--uri", config.MONGODB_URI, f"--archive={archive_path}"]
            if low.endswith(".gz"):
                cmd.append("--gzip")
            result = subprocess.run(cmd, capture_output=True, text=True)
            if result.returncode != 0:
                return f"❌ Restore failed: {result.stderr.strip()}"
            return "✅ Restore successful!"

        # Legacy .zip backup support
        extract_path = archive_path.replace(".zip", "") + "_extracted"
        shutil.rmtree(extract_path, ignore_errors=True)
        os.makedirs(extract_path, exist_ok=True)
        shutil.unpack_archive(archive_path, extract_path)

        has_gz = any(
            fname.endswith(".bson.gz")
            for _r, _d, fnames in os.walk(extract_path)
            for fname in fnames
        )
        cmd = ["mongorestore", "--uri", config.MONGODB_URI]
        if has_gz:
            cmd.append("--gzip")
        cmd.append(extract_path)

        result = subprocess.run(cmd, capture_output=True, text=True)
        shutil.rmtree(extract_path, ignore_errors=True)
        if result.returncode != 0:
            return f"❌ Restore failed: {result.stderr.strip()}"
        return "✅ Restore successful!"
    except Exception as e:
        return f"❌ Restore error: {e}"


async def _record_backup_meta(app_or_bot, file_id: str, message_id: int | None = None, chat_id: int | None = None):
    payload = {
        "file_id": file_id,
        "message_id": message_id,
        "chat_id": chat_id or config.LOG_CHANNEL,
        "updated": time.time(),
    }
    try:
        with open(BACKUP_FILE_JSON, "w", encoding="utf-8") as jf:
            json.dump(payload, jf, indent=2)
    except Exception as e:
        log.warning("Failed writing %s: %s", BACKUP_FILE_JSON, e)

    try:
        await dbase.set_latest_backup_meta(
            file_id=file_id,
            message_id=message_id,
            chat_id=chat_id or config.LOG_CHANNEL,
        )
    except Exception:
        pass

    bot = getattr(app_or_bot, "bot", app_or_bot)
    target_ch = chat_id or config.LOG_CHANNEL
    if message_id and target_ch:
        with suppress(Exception):
            await bot.pin_chat_message(chat_id=target_ch, message_id=message_id, disable_notification=True)


async def _resolve_latest_backup_info(app: Application) -> dict | None:
    """Return latest backup metadata dict: {file_id, chat_id, message_id, file_name, updated}."""
    candidates: list[tuple[float, dict]] = []

    if config.LOG_CHANNEL:
        try:
            chat = await app.bot.get_chat(config.LOG_CHANNEL)
            pinned = getattr(chat, "pinned_message", None)
            if pinned and pinned.document:
                fname = (pinned.document.file_name or "").lower()
                if _is_backup_filename(fname) or "backup" in (pinned.caption or "").lower():
                    ts = pinned.date.timestamp() if getattr(pinned, "date", None) else time.time()
                    candidates.append(
                        (
                            ts,
                            {
                                "file_id": pinned.document.file_id,
                                "chat_id": config.LOG_CHANNEL,
                                "message_id": pinned.message_id,
                                "file_name": pinned.document.file_name or "",
                                "file_size": getattr(pinned.document, "file_size", 0) or 0,
                            },
                        )
                    )
        except Exception:
            pass

    if os.path.exists(BACKUP_FILE_JSON):
        try:
            with open(BACKUP_FILE_JSON, "r", encoding="utf-8") as jf:
                data = json.load(jf)
                if data.get("file_id") or data.get("message_id"):
                    candidates.append((float(data.get("updated") or 0.0), data))
        except Exception:
            pass

    try:
        meta = await dbase.get_latest_backup_meta()
        if meta and (meta.get("file_id") or meta.get("message_id")):
            candidates.append((float(meta.get("updated") or 0.0), meta))
    except Exception:
        pass

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


async def _resolve_latest_backup_file_id(app: Application) -> str | None:
    info = await _resolve_latest_backup_info(app)
    return info.get("file_id") if info else None


async def _resolve_peer_hint(bot, chat_id: int) -> str | int:
    """Prefer @username when available so MTProto resolves entities even on a fresh session."""
    with suppress(Exception):
        chat = await bot.get_chat(chat_id)
        uname = getattr(chat, "username", None)
        if uname:
            return f"@{uname}"
    return chat_id


async def _mtproto_upload_single(
    bot,
    targets: list[tuple[int, str]],
    file_path: str,
) -> dict[int, dict]:
    """Upload ONE single file (up to 2 GB) to all targets via Pyrogram or Telethon MTProto.

    Returns `{chat_id: {"message_id": int, "file_id": str | None}}` for every target that succeeded.
    """
    backend = _mtproto_backend()
    if not backend or not targets:
        return {}

    os.makedirs(MTPROTO_SESSION_DIR, exist_ok=True)
    hints = {cid: await _resolve_peer_hint(bot, cid) for cid, _ in targets}
    results: dict[int, dict] = {}

    async with _MTPROTO_LOCK:
        if backend == "pyrogram":
            from pyrogram import Client as PyroClient  # type: ignore

            client = PyroClient(
                name="mtproto_backup_pyro",
                api_id=config.API_ID,
                api_hash=config.API_HASH,
                bot_token=config.BOT_TOKEN,
                workdir=MTPROTO_SESSION_DIR,
                no_updates=True,
            )
            try:
                await client.start()
                uploaded_file_id: str | None = None
                for cid, caption in targets:
                    peer = hints[cid]
                    try:
                        doc_src = uploaded_file_id or file_path
                        sent = await client.send_document(chat_id=peer, document=doc_src, caption=caption)
                        fid = getattr(getattr(sent, "document", None), "file_id", None)
                        if fid and not uploaded_file_id:
                            uploaded_file_id = fid
                        results[cid] = {"message_id": sent.id, "file_id": fid}
                    except Exception as e:
                        log.warning("MTProto (pyrogram) upload to %s failed: %s", cid, e)
            except Exception as e:
                log.warning("MTProto (pyrogram) session error: %s", e)
            finally:
                with suppress(Exception):
                    await client.stop()
            return results

        if backend == "telethon":
            from telethon import TelegramClient  # type: ignore

            sess_path = os.path.join(MTPROTO_SESSION_DIR, "mtproto_backup_telethon")
            client = TelegramClient(sess_path, config.API_ID, config.API_HASH, receive_updates=False)
            try:
                await client.start(bot_token=config.BOT_TOKEN)
                uploaded_media = None
                for cid, caption in targets:
                    peer = hints[cid]
                    try:
                        entity = await client.get_input_entity(peer)
                        sent = await client.send_file(
                            entity,
                            uploaded_media if uploaded_media is not None else file_path,
                            caption=caption,
                            force_document=True,
                        )
                        if uploaded_media is None and getattr(sent, "media", None):
                            uploaded_media = sent.media
                        results[cid] = {"message_id": sent.id, "file_id": None}
                    except Exception as e:
                        log.warning("MTProto (telethon) upload to %s failed: %s", cid, e)
            except Exception as e:
                log.warning("MTProto (telethon) session error: %s", e)
            finally:
                with suppress(Exception):
                    await client.disconnect()
            return results

    return results


async def _mtproto_download_message(bot, chat_id: int, message_id: int, dest_path: str) -> str | None:
    """Download a backup file up to 2 GB via Pyrogram or Telethon MTProto (bypasses 20 MB Bot API cap)."""
    backend = _mtproto_backend()
    if not backend:
        return None

    os.makedirs(MTPROTO_SESSION_DIR, exist_ok=True)
    peer = await _resolve_peer_hint(bot, chat_id)

    async with _MTPROTO_LOCK:
        if backend == "pyrogram":
            from pyrogram import Client as PyroClient  # type: ignore

            client = PyroClient(
                name="mtproto_backup_pyro",
                api_id=config.API_ID,
                api_hash=config.API_HASH,
                bot_token=config.BOT_TOKEN,
                workdir=MTPROTO_SESSION_DIR,
                no_updates=True,
            )
            try:
                await client.start()
                m = await client.get_messages(peer, message_id)
                if not m or not getattr(m, "document", None):
                    return None
                return await client.download_media(m, file_name=dest_path)
            except Exception as e:
                log.warning("MTProto (pyrogram) download failed: %s", e)
                return None
            finally:
                with suppress(Exception):
                    await client.stop()

        if backend == "telethon":
            from telethon import TelegramClient  # type: ignore

            sess_path = os.path.join(MTPROTO_SESSION_DIR, "mtproto_backup_telethon")
            client = TelegramClient(sess_path, config.API_ID, config.API_HASH, receive_updates=False)
            try:
                await client.start(bot_token=config.BOT_TOKEN)
                entity = await client.get_input_entity(peer)
                m = await client.get_messages(entity, ids=message_id)
                if not m or not getattr(m, "media", None):
                    return None
                return await client.download_media(m, file=dest_path)
            except Exception as e:
                log.warning("MTProto (telethon) download failed: %s", e)
                return None
            finally:
                with suppress(Exception):
                    await client.disconnect()

    return None


async def auto_restore_latest_backup(app: Application) -> str:
    info = await _resolve_latest_backup_info(app)
    if not info:
        return "No recent backup found (skipped restore)"

    file_id = info.get("file_id")
    src_chat = info.get("chat_id") or config.LOG_CHANNEL
    src_mid = info.get("message_id")
    fname = (info.get("file_name") or "").lower()
    ext = ".archive.gz" if fname.endswith(".gz") else (".zip" if fname.endswith(".zip") else ".archive.gz")

    os.makedirs("./backup", exist_ok=True)
    file_path = f"./backup/auto_restore_{int(time.time())}{ext}"
    try:
        downloaded = False
        if file_id and int(info.get("file_size") or 0) <= PTB_MAX_DOWNLOAD_BYTES:
            try:
                tg_file = await app.bot.get_file(file_id)
                remote_path = (getattr(tg_file, "file_path", None) or "").lower()
                if remote_path.endswith(".zip") and not file_path.endswith(".zip"):
                    file_path = file_path.rsplit(".", 2)[0] + ".zip"
                await tg_file.download_to_drive(custom_path=file_path)
                downloaded = os.path.exists(file_path)
            except Exception as e:
                log.info("PTB get_file fallback to MTProto (%s)", e)

        if not downloaded and src_chat and src_mid:
            out = await _mtproto_download_message(app.bot, int(src_chat), int(src_mid), file_path)
            downloaded = bool(out and os.path.exists(out))
            if downloaded and out:
                file_path = out

        if not downloaded or not os.path.exists(file_path):
            return "Failed to download latest backup file"

        result = await asyncio.to_thread(restore_db, file_path)
        if file_id:
            await _record_backup_meta(app.bot, file_id=file_id, message_id=src_mid, chat_id=src_chat)
        return result
    except Exception as e:
        log.warning("Auto-restore failed: %s", e)
        return f"Restore skipped ({e})"
    finally:
        if file_path:
            with suppress(OSError):
                os.remove(file_path)


async def _upload_backup_parts(bot, target_chat_id: int, parts: list[str], total_bytes: int, label: str):
    """Upload one or more compressed backup parts via PTB Bot API; returns last Message."""
    total_parts = len(parts)
    last_msg = None
    for idx, part_path in enumerate(parts, 1):
        part_size = _fmt_size(os.path.getsize(part_path))
        if total_parts == 1:
            caption = f"{label} ({_fmt_size(total_bytes)})"
        else:
            caption = f"{label} — Part {idx}/{total_parts} ({part_size} / total {_fmt_size(total_bytes)})"
        with open(part_path, "rb") as fh:
            last_msg = await bot.send_document(
                chat_id=target_chat_id,
                document=fh,
                filename=os.path.basename(part_path),
                caption=caption,
            )
    return last_msg


async def _deliver_backup(
    bot,
    targets: list[tuple[int, str]],
    archive_path: str,
    total_bytes: int,
) -> tuple[dict[int, dict], int, str, list[str]]:
    """Deliver single-file backup to targets:
    - <= 48 MB: single file directly via PTB Bot API
    - > 48 MB up to 2 GB: single file via MTProto (Pyrogram/Telethon)
    - Fallback if MTProto unavailable or peer unresolved: 48 MB split parts via PTB Bot API.

    Returns `(results_by_chat_id, parts_count, transport_label, extra_files_to_cleanup)`.
    """
    results: dict[int, dict] = {}
    extra_cleanup: list[str] = []

    if total_bytes <= MAX_UPLOAD_BYTES:
        for cid, label in targets:
            sent = await _upload_backup_parts(bot, cid, [archive_path], total_bytes, label)
            if sent:
                fid = sent.document.file_id if sent.document else None
                results[cid] = {"message_id": sent.message_id, "file_id": fid}
        return results, 1, "Bot API (single file)", extra_cleanup

    # > 48 MB: try MTProto single-file upload (supports up to 2 GB!)
    remaining: list[tuple[int, str]] = list(targets)
    if total_bytes <= MTPROTO_MAX_BYTES and _mtproto_backend():
        mt_targets = [(cid, f"{label} ({_fmt_size(total_bytes)})") for cid, label in targets]
        mt_res = await _mtproto_upload_single(bot, mt_targets, archive_path)
        results.update(mt_res)
        remaining = [(cid, label) for cid, label in targets if cid not in mt_res]
        if not remaining:
            return results, 1, f"MTProto/{_mtproto_backend()} (single file, up to 2 GB)", extra_cleanup

    # Fallback: split into <= 48 MB parts for any remaining targets
    parts = _split_file(archive_path, MAX_UPLOAD_BYTES)
    if len(parts) > 1:
        extra_cleanup.extend(parts)
    for cid, label in remaining:
        sent = await _upload_backup_parts(bot, cid, parts, total_bytes, label)
        if sent:
            fid = sent.document.file_id if sent.document else None
            results[cid] = {"message_id": sent.message_id, "file_id": fid}
    transport = "MTProto + split fallback" if len(results) > len(remaining) else "Bot API (split)"
    return results, len(parts), transport, extra_cleanup


def _cleanup_paths(base_dir: str, extra_files: list[str] | None) -> None:
    shutil.rmtree(base_dir, ignore_errors=True)
    for p in extra_files or []:
        with suppress(OSError):
            os.remove(p)
    for suffix in (".archive.gz", ".zip"):
        with suppress(OSError):
            os.remove(f"{base_dir}{suffix}")


async def handle_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return

    status_msg = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "Database Backup",
            f"🔄 Dumping <code>{esc(config.DATABASE_NAME)}</code> in one go with <code>mongodump --archive --gzip</code>...",
            fallback_emoji="🔄",
        ),
        reply_to=msg.message_id,
    )
    status_id = getattr(status_msg, "message_id", None) if not isinstance(status_msg, dict) else status_msg.get("message_id")

    safe_name = config.DATABASE_NAME.replace(" ", "_")
    path = f"./backup/{safe_name}_{int(time.time())}"
    archive_path, total_bytes, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)

    if not archive_path:
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel("Backup Failed", f"❌ {esc(error_msg)}", fallback_emoji="🔥"),
            )
        return

    via_hint = (
        f"MTProto ({_mtproto_backend()})"
        if total_bytes > MAX_UPLOAD_BYTES and _mtproto_backend()
        else "Bot API"
    )
    if status_id:
        await rp.edit_message_panel(
            ctx.bot,
            chat.id,
            status_id,
            rp.quick_panel(
                "Uploading Backup",
                f"• Size: <b>{_fmt_size(total_bytes)}</b>\n"
                f"• Transport: <code>{via_hint}</code>\n"
                f"• Uploading single archive to Telegram...",
                fallback_emoji="🔄",
            ),
        )

    extra_cleanup: list[str] = [archive_path]
    try:
        targets: list[tuple[int, str]] = []
        if config.LOG_CHANNEL:
            targets.append((config.LOG_CHANNEL, f"🔄 Manual Backup — {config.BOT_NAME}"))
        targets.append((user.id, f"✅ Database Backup — {config.DATABASE_NAME}"))

        res_map, parts_cnt, transport, split_files = await _deliver_backup(ctx.bot, targets, archive_path, total_bytes)
        extra_cleanup.extend(split_files)

        if config.LOG_CHANNEL and config.LOG_CHANNEL in res_map and parts_cnt == 1:
            ch_info = res_map[config.LOG_CHANNEL]
            await _record_backup_meta(
                ctx.bot,
                ch_info.get("file_id") or "",
                ch_info.get("message_id"),
                config.LOG_CHANNEL,
            )
        elif not config.LOG_CHANNEL and user.id in res_map and parts_cnt == 1:
            u_info = res_map[user.id]
            if u_info.get("file_id"):
                await _record_backup_meta(ctx.bot, u_info["file_id"], u_info.get("message_id"))

        if status_id:
            note = (
                f"• Database: <code>{esc(config.DATABASE_NAME)}</code>\n"
                f"• Archive Size: <b>{_fmt_size(total_bytes)}</b>\n"
                f"• Transport: <code>{esc(transport)}</code>\n"
                f"• Files Sent: <b>{parts_cnt}</b>"
            )
            if parts_cnt > 1:
                note += "\n• Combine parts with <code>cat *.archive.gz.* &gt; backup.archive.gz</code> before restoring."
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel("Backup Completed", note, fallback_emoji="✨"),
            )
    except Exception as e:
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel(
                    "Backup Upload Failed",
                    f"❌ Failed to send backup: <code>{esc(e)}</code>\n• Archive size: <b>{_fmt_size(total_bytes)}</b>",
                    fallback_emoji="🔥",
                ),
            )
    finally:
        _cleanup_paths(path, extra_cleanup)


async def handle_restore(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return

    if not msg.reply_to_message or not msg.reply_to_message.document:
        status_msg = await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Restore Database", "🔄 Fetching latest backup from channel...", fallback_emoji="🔄"),
            reply_to=msg.message_id,
        )
        status_id = getattr(status_msg, "message_id", None) if not isinstance(status_msg, dict) else status_msg.get("message_id")
        res = await auto_restore_latest_backup(ctx.application)
        if status_id:
            await rp.edit_message_panel(
                ctx.bot, chat.id, status_id, rp.quick_panel("Restore Result", esc(res), fallback_emoji="✨")
            )
        return

    status_msg = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Restore Database", "🔄 Downloading & restoring backup...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    status_id = getattr(status_msg, "message_id", None) if not isinstance(status_msg, dict) else status_msg.get("message_id")

    doc = msg.reply_to_message.document
    orig_name = (doc.file_name or "").lower()
    ext = ".archive.gz" if orig_name.endswith(".gz") else (".archive" if orig_name.endswith(".archive") else ".zip")
    file_path = f"./backup/restore_{doc.file_unique_id}{ext}"
    os.makedirs("./backup", exist_ok=True)
    try:
        downloaded = False
        if (doc.file_size or 0) <= PTB_MAX_DOWNLOAD_BYTES:
            try:
                tg_file = await ctx.bot.get_file(doc.file_id)
                await tg_file.download_to_drive(custom_path=file_path)
                downloaded = os.path.exists(file_path)
            except Exception as e:
                log.info("PTB restore get_file fallback to MTProto (%s)", e)

        if not downloaded:
            out = await _mtproto_download_message(ctx.bot, chat.id, msg.reply_to_message.message_id, file_path)
            if out and os.path.exists(out):
                file_path = out
                downloaded = True

        if not downloaded:
            raise RuntimeError(
                "File exceeds 20 MB Bot API download limit and MTProto (API_ID/API_HASH + telethon/pyrogram) is unavailable."
            )
    except Exception as e:
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel("Restore Failed", f"❌ Failed to download backup: <code>{esc(e)}</code>", fallback_emoji="🔥"),
            )
        return

    result = await asyncio.to_thread(restore_db, file_path)
    await _record_backup_meta(ctx.bot, file_id=doc.file_id, message_id=msg.reply_to_message.message_id, chat_id=chat.id)
    with suppress(OSError):
        os.remove(file_path)
    if status_id:
        await rp.edit_message_panel(
            ctx.bot, chat.id, status_id, rp.quick_panel("Restore Result", esc(result), fallback_emoji="✨")
        )


def _git_pull_sync() -> tuple[bool, str]:
    if not shutil.which("git"):
        return False, "git binary not found"
    try:
        res = subprocess.run(
            ["git", "pull", "--ff-only"],
            cwd=str(config.BASE_DIR),
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = (res.stdout or res.stderr or "").strip()
        return res.returncode == 0, out[:400] or "Up to date"
    except Exception as e:
        return False, str(e)


async def handle_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner/Dev/Hokage-only /restart [pull] (and /update) — clean reboot with Rich Panel confirmation."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if not (is_bot_owner(user.id) or is_dev(user.id) or is_hokage(user.id)):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Restricted", "Only Bot Owners, Devs, or Hokages can restart the bot.", fallback_emoji="🔐"),
            reply_to=msg.message_id,
        )
        return

    cmd_word = (msg.text or "").split()[0].split("@")[0].lstrip("./").lower()
    do_pull = cmd_word == "update" or (ctx.args and ctx.args[0].lower() in ("pull", "update", "-p"))

    status_msg = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            f"Restarting {config.BOT_NAME}",
            "🔄 Pulling latest changes & rebooting..." if do_pull else "🔄 Saving state & rebooting process...",
            fallback_emoji="🔄",
        ),
        reply_to=msg.message_id,
    )
    status_id = getattr(status_msg, "message_id", None) if not isinstance(status_msg, dict) else status_msg.get("message_id")

    pull_note = ""
    if do_pull:
        ok, out = await asyncio.to_thread(_git_pull_sync)
        pull_note = f"{'✅' if ok else '⚠️'} git pull: {out}"
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel(
                    f"Restarting {config.BOT_NAME}",
                    f"• <code>{esc(pull_note)}</code>\n• ⚡ Rebooting process now...",
                    fallback_emoji="🔄",
                ),
            )

    by_name = user.full_name or user.first_name or str(user.id)
    if status_id:
        try:
            with open(RESTART_STATE_JSON, "w", encoding="utf-8") as rf:
                json.dump(
                    {
                        "chat_id": chat.id,
                        "message_id": status_id,
                        "pull_note": pull_note,
                        "by_id": user.id,
                        "by_name": by_name,
                        "ts": time.time(),
                    },
                    rf,
                )
        except Exception:
            pass

    if config.LOG_CHANNEL:
        now_ist = datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")
        log_body = (
            f"• <b>Triggered By:</b> {esc(by_name)} (<code>{user.id}</code>)\n"
            f"• <b>Mode:</b> <code>{'git pull + restart' if do_pull else 'restart'}</code>\n"
            f"• <b>Time:</b> <code>{now_ist}</code>"
        )
        if pull_note:
            log_body += f"\n• <b>Git:</b> <code>{esc(pull_note)}</code>"
        with suppress(Exception):
            await asyncio.wait_for(
                rp.send_panel(
                    ctx,
                    config.LOG_CHANNEL,
                    rp.quick_panel(
                        f"{config.BOT_NAME} Restarting",
                        log_body,
                        fallback_emoji="🔄",
                        include_footer=True,
                    ),
                ),
                timeout=4.0,
            )

    await asyncio.sleep(0.3)
    with suppress(Exception):
        await dbase.close_db()
    os.execv(sys.executable, [sys.executable] + sys.argv)


async def _on_channel_backup_doc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.document:
        return
    if _is_backup_filename(msg.document.file_name):
        await _record_backup_meta(ctx.bot, msg.document.file_id, msg.message_id, msg.chat_id)


async def scheduled_backup(app: Application):
    if not config.LOG_CHANNEL:
        return
    safe_name = config.DATABASE_NAME.replace(" ", "_")
    path = f"./backup/{safe_name}_{int(time.time())}"
    archive_path, total_bytes, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)
    if not archive_path:
        log.error("Scheduled backup failed: %s", error_msg)
        return
    extra_cleanup: list[str] = [archive_path]
    try:
        res_map, parts_cnt, _transport, split_files = await _deliver_backup(
            app.bot,
            [(config.LOG_CHANNEL, f"🔄 Automatic Backup — {config.BOT_NAME}")],
            archive_path,
            total_bytes,
        )
        extra_cleanup.extend(split_files)
        if config.LOG_CHANNEL in res_map and parts_cnt == 1:
            ch_info = res_map[config.LOG_CHANNEL]
            await _record_backup_meta(
                app.bot,
                ch_info.get("file_id") or "",
                ch_info.get("message_id"),
                config.LOG_CHANNEL,
            )
    except Exception as e:
        log.error("Failed uploading scheduled backup: %s", e)
    finally:
        _cleanup_paths(path, extra_cleanup)


async def _scheduler_loop(app: Application):
    last_key = None
    while True:
        try:
            now = datetime.now(IST)
            key = (now.date(), now.hour)
            if now.hour in BACKUP_HOURS and now.minute == 0 and key != last_key:
                last_key = key
                await scheduled_backup(app)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.error("Backup scheduler loop error: %s", e)
        await asyncio.sleep(30)


async def start(app: Application) -> dict | None:
    restart_info: dict | None = None
    if os.path.exists(RESTART_STATE_JSON):
        try:
            with open(RESTART_STATE_JSON, "r", encoding="utf-8") as rf:
                state = json.load(rf)
            os.remove(RESTART_STATE_JSON)
            cid, mid = state.get("chat_id"), state.get("message_id")
            took = max(0.1, time.time() - float(state.get("ts") or time.time()))
            pull_note = state.get("pull_note") or ""
            state["took"] = took
            restart_info = state
            body = f"✨ Reboot completed in <code>{took:.1f}s</code>."
            if pull_note:
                body += f"\n• <code>{esc(pull_note)}</code>"
            if cid and mid:
                await rp.edit_message_panel(
                    app.bot,
                    cid,
                    mid,
                    rp.quick_panel(f"{config.BOT_NAME} Restarted!", body, fallback_emoji="✨", include_footer=True),
                )
        except Exception as e:
            log.debug("restart state restore failed: %s", e)
            with suppress(OSError):
                os.remove(RESTART_STATE_JSON)
    app.bot_data["backup_task"] = asyncio.create_task(_scheduler_loop(app), name="backup")
    return restart_info


async def stop(app: Application):
    task = app.bot_data.pop("backup_task", None)
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def handle_migrate_db(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner-only /migratedb [old_db_name] — imports legacy Nobara users & groups into current DB."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    src_name = ctx.args[0] if ctx.args else config.OLD_NOBARA_DB
    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Database Migration", f"🔄 Migrating users & groups from <code>{esc(src_name)}</code>...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    status_id = getattr(status, "message_id", None) if not isinstance(status, dict) else status.get("message_id")
    res = await dbase.migrate_from_nobara(src_name)
    if not res.get("found"):
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel("Migration Skipped", f"⚠️ Database <code>{esc(src_name)}</code> not found.", fallback_emoji="🔥"),
            )
        return
    if status_id:
        await rp.edit_message_panel(
            ctx.bot,
            chat.id,
            status_id,
            rp.quick_panel(
                f"Migration Complete ({src_name})",
                f"• Users imported: <code>{res['users']}</code> (total <b>{res['total_users']:,}</b>)\n"
                f"• Groups imported: <code>{res['groups']}</code> (total <b>{res['total_groups']:,}</b>)\n"
                f"• User info: <code>{res['user_info']}</code> • GMutes: <code>{res['gmute']}</code> • GBans: <code>{res['gban']}</code>",
                fallback_emoji="✨",
            ),
        )


def register(app: Application):
    dual_command(app, "backup", handle_backup, group_only=False)
    dual_command(app, "restore", handle_restore, group_only=False)
    dual_command(app, ["restart", "update"], handle_restart, group_only=False)
    dual_command(app, "migratedb", handle_migrate_db, group_only=False)
    if config.LOG_CHANNEL:
        app.add_handler(
            MessageHandler(filters.Chat(config.LOG_CHANNEL) & filters.Document.ALL, _on_channel_backup_doc),
            group=config.BACKUP_CHANNEL_GROUP,
        )
