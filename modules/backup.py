"""Database Backup (mongodump/mongorestore), Auto-Restore from Backup Channel & /restart."""
from __future__ import annotations

import asyncio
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
from telegram.constants import ParseMode
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import config
import database as dbase
from common import T, dual_command, esc, is_bot_owner, is_dev
from modules.roleassign import is_hokage

log = logging.getLogger("backup")

IST = timezone(timedelta(hours=5, minutes=30), "IST")
BACKUP_FILE_JSON = config.BACKUP_FILE_JSON
RESTART_STATE_JSON = ".restart_state.json"
BACKUP_HOURS = [0, 6, 12, 18]

COMMANDS = [
    ("backup", "Create & upload MongoDB backup (Owner)"),
    ("restore", "Restore MongoDB backup from file or channel (Owner)"),
    ("restart", "Fetch latest backup and restart bot (Owner/Dev)"),
]


def backup_db(db_name: str, path: str):
    """Run mongodump and zip the output directory."""
    if not shutil.which("mongodump"):
        return None, "mongodump binary not found in PATH"
    try:
        os.makedirs(path, exist_ok=True)
        result = subprocess.run(
            ["mongodump", "--uri", config.MONGODB_URI, "--db", db_name, "--out", path],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            return None, f"Backup failed: {result.stderr.strip()}"
        zip_path = shutil.make_archive(path, "zip", path)
        return zip_path, None
    except Exception as e:
        return None, f"Backup error: {e}"


def restore_db(zip_path: str) -> str:
    """Unpack backup archive and run mongorestore."""
    if not shutil.which("mongorestore"):
        return "❌ mongorestore binary not found in PATH"
    try:
        extract_path = zip_path.replace(".zip", "")
        shutil.rmtree(extract_path, ignore_errors=True)
        os.makedirs(extract_path, exist_ok=True)
        shutil.unpack_archive(zip_path, extract_path)
        result = subprocess.run(
            ["mongorestore", "--uri", config.MONGODB_URI, extract_path],
            capture_output=True,
            text=True,
        )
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
        return "No recent backup found (skipped auto-restore)"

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
        return f"Auto-restore skipped ({e})"
    finally:
        with suppress(OSError):
            os.remove(file_path)
        shutil.rmtree(file_path.replace(".zip", ""), ignore_errors=True)


async def handle_backup(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_bot_owner(user.id):
        return
    status_msg = await msg.reply_text(T("<blockquote>🔄 Starting database backup...</blockquote>"), parse_mode=ParseMode.HTML)
    path = f"./backup/{config.BOT_NAME}"
    zip_path, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)

    if zip_path:
        await status_msg.edit_text(T("<blockquote>📤 Uploading backup file...</blockquote>"), parse_mode=ParseMode.HTML)
        try:
            if config.LOG_CHANNEL:
                with open(zip_path, "rb") as f_log:
                    ch_msg = await ctx.bot.send_document(
                        chat_id=config.LOG_CHANNEL,
                        document=f_log,
                        filename=os.path.basename(zip_path),
                        caption=f"🔄 Manual Backup - {config.BOT_NAME}",
                    )
                if ch_msg and ch_msg.document:
                    await _record_backup_meta(ctx.bot, ch_msg.document.file_id, ch_msg.message_id, config.LOG_CHANNEL)

            with open(zip_path, "rb") as f:
                sent = await ctx.bot.send_document(
                    chat_id=user.id,
                    document=f,
                    filename=os.path.basename(zip_path),
                    caption="✅ Database Backup",
                )
            if sent and sent.document and not config.LOG_CHANNEL:
                await _record_backup_meta(ctx.bot, sent.document.file_id, sent.message_id)
            await status_msg.edit_text(T("<blockquote>✅ Backup completed and uploaded!</blockquote>"), parse_mode=ParseMode.HTML)
        except Exception as e:
            await status_msg.edit_text(T(f"<blockquote>❌ Failed to send backup: <code>{esc(e)}</code></blockquote>"), parse_mode=ParseMode.HTML)
        shutil.rmtree(path, ignore_errors=True)
        with suppress(OSError):
            os.remove(zip_path)
    else:
        await status_msg.edit_text(T(f"<blockquote>❌ {esc(error_msg)}</blockquote>"), parse_mode=ParseMode.HTML)


async def handle_restore(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_bot_owner(user.id):
        return
    if not msg.reply_to_message or not msg.reply_to_message.document:
        status_msg = await msg.reply_text(T("<blockquote>🔄 Fetching &amp; restoring latest backup from channel...</blockquote>"), parse_mode=ParseMode.HTML)
        res = await auto_restore_latest_backup(ctx.application)
        await status_msg.edit_text(T(f"<blockquote>{esc(res)}</blockquote>"), parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text(T("<blockquote>🔄 Starting restore process...</blockquote>"), parse_mode=ParseMode.HTML)
    doc = msg.reply_to_message.document
    file_path = f"./backup/restore_{doc.file_unique_id}.zip"
    os.makedirs("./backup", exist_ok=True)
    try:
        tg_file = await ctx.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=file_path)
    except Exception as e:
        await status_msg.edit_text(T(f"<blockquote>❌ Failed to download backup: <code>{esc(e)}</code></blockquote>"), parse_mode=ParseMode.HTML)
        return
    result = await asyncio.to_thread(restore_db, file_path)
    await _record_backup_meta(ctx.bot, file_id=doc.file_id)
    with suppress(OSError):
        os.remove(file_path)
    shutil.rmtree(file_path.replace(".zip", ""), ignore_errors=True)
    await status_msg.edit_text(T(f"<blockquote>{esc(result)}</blockquote>"), parse_mode=ParseMode.HTML)


async def handle_restart(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, user = update.effective_message, update.effective_user
    if not msg or not user:
        return
    if not (is_bot_owner(user.id) or is_dev(user.id) or is_hokage(user.id)):
        await msg.reply_text(T("<blockquote>❌ Only Bot Owners, Devs, or Hokages can restart the bot.</blockquote>"), parse_mode=ParseMode.HTML)
        return
    status_msg = await msg.reply_text(
        T(f"<blockquote>🔄 <b>Restarting {esc(config.BOT_NAME)}...</b>\n📥 Syncing latest backup...</blockquote>"),
        parse_mode=ParseMode.HTML,
    )
    restore_res = await auto_restore_latest_backup(ctx.application)
    with suppress(Exception):
        await status_msg.edit_text(
            T(f"<blockquote>🔄 <b>Restarting...</b>\n📦 Backup: <code>{esc(restore_res)}</code>\n⚡ Rebooting process now...</blockquote>"),
            parse_mode=ParseMode.HTML,
        )
    try:
        with open(RESTART_STATE_JSON, "w", encoding="utf-8") as rf:
            json.dump(
                {"chat_id": status_msg.chat_id, "message_id": status_msg.message_id, "restore_status": restore_res, "ts": time.time()},
                rf,
            )
    except Exception:
        pass
    await asyncio.sleep(0.5)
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
    path = f"./backup/{config.BOT_NAME}"
    zip_path, error_msg = await asyncio.to_thread(backup_db, config.DATABASE_NAME, path)
    if not zip_path:
        log.error("Scheduled backup failed: %s", error_msg)
        return
    try:
        with open(zip_path, "rb") as f:
            message = await app.bot.send_document(
                chat_id=config.LOG_CHANNEL,
                document=f,
                filename=os.path.basename(zip_path),
                caption=f"🔄 Automatic Backup - {config.BOT_NAME}",
            )
        if message and message.document:
            await _record_backup_meta(app.bot, message.document.file_id, message.message_id, config.LOG_CHANNEL)
    except Exception as e:
        log.error("Failed uploading scheduled backup: %s", e)
    finally:
        shutil.rmtree(path, ignore_errors=True)
        with suppress(OSError):
            os.remove(zip_path)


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
    restore_status = await auto_restore_latest_backup(app) if config.LOG_CHANNEL else "skipped (LOG_CHANNEL not set)"
    if os.path.exists(RESTART_STATE_JSON):
        try:
            with open(RESTART_STATE_JSON, "r", encoding="utf-8") as rf:
                state = json.load(rf)
            os.remove(RESTART_STATE_JSON)
            cid, mid = state.get("chat_id"), state.get("message_id")
            took = time.time() - float(state.get("ts") or time.time())
            if cid and mid:
                await app.bot.edit_message_text(
                    chat_id=cid,
                    message_id=mid,
                    text=T(
                        f"<blockquote>✅ <b>{esc(config.BOT_NAME)} Restarted!</b> (in <code>{took:.1f}s</code>)\n"
                        f"📦 Backup status: <code>{esc(restore_status)}</code></blockquote>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
        except Exception:
            with suppress(OSError):
                os.remove(RESTART_STATE_JSON)
    app.bot_data["backup_task"] = asyncio.create_task(_scheduler_loop(app), name="backup")
    return restore_status


async def stop(app: Application):
    task = app.bot_data.pop("backup_task", None)
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def handle_migrate_db(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner-only /migratedb [old_db_name] — imports legacy Nobara users & groups into current DB."""
    msg, user = update.effective_message, update.effective_user
    if not msg or not user or not is_bot_owner(user.id):
        return
    src_name = ctx.args[0] if ctx.args else config.OLD_NOBARA_DB
    status = await msg.reply_text(
        T(f"<blockquote>🔄 Migrating users &amp; groups from legacy DB <code>{esc(src_name)}</code>...</blockquote>"),
        parse_mode=ParseMode.HTML,
    )
    res = await dbase.migrate_from_nobara(src_name)
    if not res.get("found"):
        await status.edit_text(
            T(f"<blockquote>⚠️ Database <code>{esc(src_name)}</code> not found on local MongoDB.</blockquote>"),
            parse_mode=ParseMode.HTML,
        )
        return
    await status.edit_text(
        T(
            f"<blockquote>✅ <b>Migration Complete ({esc(src_name)})</b>\n\n"
            f"• Users imported: <code>{res['users']}</code>\n"
            f"• Groups imported: <code>{res['groups']}</code>\n"
            f"• Custom user info: <code>{res['user_info']}</code>\n"
            f"• Announcements: <code>{res['announcements']}</code>\n"
            f"• GMutes: <code>{res['gmute']}</code> • GBans: <code>{res['gban']}</code></blockquote>"
        ),
        parse_mode=ParseMode.HTML,
    )


def register(app: Application):
    dual_command(app, "backup", handle_backup, group_only=False)
    dual_command(app, "restore", handle_restore, group_only=False)
    dual_command(app, "restart", handle_restart, group_only=False)
    dual_command(app, "migratedb", handle_migrate_db, group_only=False)
    if config.LOG_CHANNEL:
        app.add_handler(
            MessageHandler(filters.Chat(config.LOG_CHANNEL) & filters.Document.ALL, _on_channel_backup_doc),
            group=config.BACKUP_CHANNEL_GROUP,
        )
