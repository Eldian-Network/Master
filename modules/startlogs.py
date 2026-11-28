"""Start Logs plugin: log first-time /start events to an owner-chosen group (local JSON state)."""
from __future__ import annotations

import html
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, is_bot_owner, say

log = logging.getLogger("startlogs")

STATE_FILE: Path = config.DATA_DIR / "logs_state.json"
COMMANDS: list[tuple[str, str]] = []  # owner-only hidden command


def _load_state() -> dict:
    try:
        if STATE_FILE.exists():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning("logs_state load failed: %s", e)
    return {"enabled": False, "group_id": None, "total_users": 0, "logged_users": []}


def _save_state(state: dict) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning("logs_state save failed: %s", e)


async def startlogs_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return

    if chat.type != ChatType.PRIVATE:
        me = ctx.application.bot_data.get("me")
        if me:
            try:
                member = await ctx.bot.get_chat_member(chat.id, me.id)
                if member.status not in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER):
                    await say(ctx, chat.id, T("<blockquote>⚠️ Please make me an admin here first.</blockquote>"), reply_to=msg.message_id)
                    return
            except TelegramError:
                pass

    state = _load_state()
    status = "🟢 ON" if state.get("enabled") else "🔴 OFF"
    panel = rp.RichPanel(
        blocks=[
            rp.quote("Start Logs Setup", emoji_id=config.MODULE_EMOJI["log channel"], fallback="📋"),
            rp.para(
                f"• Status: <b>{status}</b>\n"
                f"• Log Destination: <code>{state.get('group_id') or 'not set'}</code>\n"
                f"• Total First-Time Starts: <b>{state.get('total_users', 0)}</b>\n\n"
                f"Tap <b>Start Logs</b> to log new /start events in this chat (<code>{chat.id}</code>)."
            ),
            rp.divider(),
            rp.row(
                rp.btn("✅ Start Logs", "logs:on", style="success"),
                rp.btn("🛑 Stop Logs", "logs:off", style="danger"),
            ),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def logs_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not is_bot_owner(qy.from_user.id):
        await qy.answer("❌ Only the bot owner can use this.", show_alert=True)
        return

    action = qy.data.split(":")[1]
    chat_id = qy.message.chat_id
    state = _load_state()

    if action == "on":
        state["enabled"] = True
        state["group_id"] = chat_id
        _save_state(state)
        await qy.answer("✅ Logs enabled")
        await rp.edit_panel(
            qy,
            rp.quick_panel(
                "Start Logs Enabled",
                f"All new <code>/start</code> events will be logged in this chat (<code>{chat_id}</code>).",
                fallback_emoji="📋",
            ),
        )
    else:
        state["enabled"] = False
        _save_state(state)
        await qy.answer("🛑 Logs disabled")
        await rp.edit_panel(
            qy,
            rp.quick_panel("Start Logs Disabled", "New <code>/start</code> events won't be logged.", fallback_emoji="🛑"),
        )


async def log_user_start(ctx: ContextTypes.DEFAULT_TYPE, user) -> None:
    """Log only a user's FIRST /start event."""
    try:
        state = _load_state()
        if not state.get("enabled") or not state.get("group_id"):
            return
        group_id = int(state["group_id"])
        logged = set(state.get("logged_users", []))
        if user.id in logged:
            return

        logged.add(user.id)
        state["logged_users"] = list(logged)
        state["total_users"] = int(state.get("total_users", 0)) + 1
        _save_state(state)

        uname = f"@{user.username}" if user.username else "no username"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        body = (
            f"• Name: {html.escape(user.first_name or 'User')}\n"
            f"• ID: <code>{user.id}</code>\n"
            f"• Username: {html.escape(uname)}\n"
            f"• Time: <code>{now}</code>\n"
            f"• Total users started: <b>{state['total_users']}</b>"
        )
        await rp.send_panel(ctx, group_id, rp.quick_panel("New User Started", body, fallback_emoji="🆕"))
    except Exception as e:
        log.debug("log_user_start failed: %s", e)


def register(app):
    dual_command(app, "startlogs", startlogs_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(logs_callback, pattern=r"^logs:"))
