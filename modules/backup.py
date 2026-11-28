"""Database Backup (mongodump --gzip + auto-split >45MB), /restore, and /restart (/update)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import zipfile
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import Update
from telegram.error import TelegramError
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
# Telegram Bot API limit is 50 MB; split safely at 45 MB per part
MAX_UPLOAD_BYTES = 45 * 1024 * 1024

COMMANDS = [
    ("backup", "Create & upload compressed MongoDB backup (Owner)"),
    ("restore", "Restore MongoDB backup from file or channel (Owner)"),
    ("restart", "Restart the bot (use '/restart pull' to git pull first)"),
]


def _fmt_size(num_bytes: int) -> str:
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.2f} {unit}"
        val /= 1024.0
    return f"{num_bytes} B"


def _split_file(file_path: str, chunk_size: int = MAX_UPLOAD_BYTES) -> list[str]:
    """Split a large archive into <= chunk_size numbered parts (.001, .002, ...)."""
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


def backup_db(db_name: str, path: str) -> tuple[list[str] | None, int, str | None]:
    """Run `mongodump --gzip`, package as zip, and auto-split if > 45 MB.

    Returns `(part_paths, total_bytes, error_msg)`.
    """
    if not shutil.which("mongodump"):
        return None, 0, "mongodump binary not found in PATH"
    try:
        shutil.rmtree(path, ignore_errors=True)
        os.makedirs(path, exist_ok=True)
        result = subprocess.run(
            ["mongodump", "--uri", config.MONGODB_URI, "--db", db_name, "--gzip", "--out", path],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None, 0, f"Backup failed: {result.stderr.strip()}"

        zip_path = f"{path}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for root, _dirs, files in os.walk(path):
                for fname in files:
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, path)
                    zf.write(full, arcname=rel)

        total_bytes = os.path.getsize(zip_path)
        parts = _split_file(zip_path, MAX_UPLOAD_BYTES)
        if len(parts) > 1:
            with suppress(OSError):
                os.remove(zip_path)
        return parts, total_bytes, None
    except Exception as e:
        return None, 0, f"Backup error: {e}"


def restore_db(zip_path: str) -> str:
    """Unpack backup archive and run `mongorestore` (auto-detecting `--gzip` dumps)."""
    if not shutil.which("mongorestore"):
        return "❌ mongorestore binary not found in PATH"
    try:
        extract_path = zip_path.replace(".zip", "") + "_extracted"
        shutil.rmtree(extract_path, ignore_errors=True)
        os.makedirs(extract_path, exist_ok=True)
        shutil.unpack_archive(zip_path, extract_path)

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


async def _resolve_latest_backup_file_id(app: Application) -> str | None:
    candidates: list[tuple[float, str]] = []

    if config.LOG_CHANNEL:
        try:
            chat = await app.bot.get_chat(config.LOG_CHANNEL)
            pinned = getattr(chat, "pinned_message", None)
            if pinned and pinned.document:
                fname = (pinned.document.file_name or "").lower()
                if fname.endswith(".zip") or "backup" in (pinned.caption or "").lower():
                    ts = pinned.date.timestamp() if getattr(pinned, "date", None) else time.time()
                    candidates.append((ts, pinned.document.file_id))
        except Exception:
            pass

    if os.path.exists(BACKUP_FILE_JSON):
        try:
            with open(BACKUP_FILE_JSON, "r", encoding="utf-8") as jf:
                data = json.load(jf)
                if data.get("file_id"):
                    candidates.append((float(data.get("updated") or 0.0), data["file_id"]))
        except Exception:
            pass

    try:
        meta = await dbase.get_latest_backup_meta()
        if meta and meta.get("file_id"):
            candidates.append((float(meta.get("updated") or 0.0), meta["file_id"]))
    except Exception:
        pass

    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


async def auto_restore_latest_backup(app: Application) -> str:
    file_id = await _resolve_latest_backup_file_id(app)
    if not file_id:
        return "No recent backup found (skipped restore)"

    os.makedirs("./backup", exist_ok=True)
    file_path = f"./backup/auto_restore_{int(time.time())}.zip"
    try:
        tg_file = await app.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=file_path)
        if not os.path.exists(file_path):
            return "Failed to download latest backup file"
        result = await asyncio.to_thread(restore_db, file_path)
        await _record_backup_meta(app.bot, file_id=file_id, chat_id=config.LOG_CHANNEL)
        return result
    except Exception as e:
        log.warning("Auto-restore failed: %s", e)
        return f"Restore skipped ({e})"
    finally:
        with suppress(OSError):
            os.remove(file_path)


async def _upload_backup_parts(bot, target_chat_id: int, parts: list[str], total_bytes: int, label: str):
    """Upload one or more compressed backup parts to target_chat_id; returns last Message."""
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


def _cleanup_paths(base_dir: str, parts: list[str] | None) -> None:
    shutil.rmtree(base_dir, ignore_errors=True)
    for p in parts or []:
        with suppress(OSError):
            os.remove(p)
    with suppress(OSError):
        os.remove(f"{base_dir}.zip")


async def handle_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return

    status_msg = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "Database Backup",
            f"🔄 Dumping & compressing <code>{esc(config.DATABASE_NAME)}</code> with gzip...",
            fallback_emoji="🔄",
        ),
        reply_to=msg.message_id,
    )
    status_id = getattr(status_msg, "message_id", None) if not isinstance(status_msg, dict) else status_msg.get("message_id")

    safe_name = config.DATABASE_NAME.replace(" ", "_")
    path = f"./backup/{safe_name}_{int(time.time())}"
    parts, total_bytes, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)

    if not parts:
        if status_id:
            await rp.edit_message_panel(
                ctx.bot,
                chat.id,
                status_id,
                rp.quick_panel("Backup Failed", f"❌ {esc(error_msg)}", fallback_emoji="🔥"),
            )
        return

    if status_id:
        await rp.edit_message_panel(
            ctx.bot,
            chat.id,
            status_id,
            rp.quick_panel(
                "Uploading Backup",
                f"• Size: <b>{_fmt_size(total_bytes)}</b>\n"
                f"• Parts: <b>{len(parts)}</b>\n"
                f"• Uploading to Telegram...",
                fallback_emoji="🔄",
            ),
        )

    try:
        if config.LOG_CHANNEL:
            ch_msg = await _upload_backup_parts(
                ctx.bot,
                config.LOG_CHANNEL,
                parts,
                total_bytes,
                f"🔄 Manual Backup — {config.BOT_NAME}",
            )
            if ch_msg and ch_msg.document and len(parts) == 1:
                await _record_backup_meta(ctx.bot, ch_msg.document.file_id, ch_msg.message_id, config.LOG_CHANNEL)

        sent = await _upload_backup_parts(
            ctx.bot,
            user.id,
            parts,
            total_bytes,
            f"✅ Database Backup — {config.DATABASE_NAME}",
        )
        if sent and sent.document and not config.LOG_CHANNEL and len(parts) == 1:
            await _record_backup_meta(ctx.bot, sent.document.file_id, sent.message_id)

        if status_id:
            note = (
                f"• Database: <code>{esc(config.DATABASE_NAME)}</code>\n"
                f"• Compressed Size: <b>{_fmt_size(total_bytes)}</b>\n"
                f"• Uploaded Parts: <b>{len(parts)}</b>"
            )
            if len(parts) > 1:
                note += "\n• Combine parts with <code>cat *.zip.* &gt; backup.zip</code> before restoring."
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
        _cleanup_paths(path, parts)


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
    file_path = f"./backup/restore_{doc.file_unique_id}.zip"
    os.makedirs("./backup", exist_ok=True)
    try:
        tg_file = await ctx.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=file_path)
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
    await _record_backup_meta(ctx.bot, file_id=doc.file_id)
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

    if status_id:
        try:
            with open(RESTART_STATE_JSON, "w", encoding="utf-8") as rf:
                json.dump(
                    {
                        "chat_id": chat.id,
                        "message_id": status_id,
                        "pull_note": pull_note,
                        "ts": time.time(),
                    },
                    rf,
                )
        except Exception:
            pass

    await asyncio.sleep(0.3)
    with suppress(Exception):
        await dbase.close_db()
    os.execv(sys.executable, [sys.executable] + sys.argv)


async def _on_channel_backup_doc(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.document:
        return
    if (msg.document.file_name or "").lower().endswith(".zip"):
        await _record_backup_meta(ctx.bot, msg.document.file_id, msg.message_id, msg.chat_id)


async def scheduled_backup(app: Application):
    if not config.LOG_CHANNEL:
        return
    safe_name = config.DATABASE_NAME.replace(" ", "_")
    path = f"./backup/{safe_name}_{int(time.time())}"
    parts, total_bytes, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)
    if not parts:
        log.error("Scheduled backup failed: %s", error_msg)
        return
    try:
        last_msg = await _upload_backup_parts(
            app.bot,
            config.LOG_CHANNEL,
            parts,
            total_bytes,
            f"🔄 Automatic Backup — {config.BOT_NAME}",
        )
        if last_msg and last_msg.document and len(parts) == 1:
            await _record_backup_meta(app.bot, last_msg.document.file_id, last_msg.message_id, config.LOG_CHANNEL)
    except Exception as e:
        log.error("Failed uploading scheduled backup: %s", e)
    finally:
        _cleanup_paths(path, parts)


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


async def start(app: Application) -> str:
    if os.path.exists(RESTART_STATE_JSON):
        try:
            with open(RESTART_STATE_JSON, "r", encoding="utf-8") as rf:
                state = json.load(rf)
            os.remove(RESTART_STATE_JSON)
            cid, mid = state.get("chat_id"), state.get("message_id")
            took = max(0.1, time.time() - float(state.get("ts") or time.time()))
            pull_note = state.get("pull_note") or ""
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
    return "backup scheduler started"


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
