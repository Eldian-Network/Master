"""Auto-delete commands in groups after execution (runs LAST at group=99)."""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

import config
import database as dbase
from common import T, dual_command, is_full_admin, say

log = logging.getLogger("cleancommand")

HELP_TXT = (
    "<b>🧹 Clean Command</b>\n\n"
    "Automatically delete commands from the chat after they're used, keeping the group clean.\n\n"
    "<b>Enable / Disable:</b>\n"
    "• <code>/cleancommand all</code> — delete every command after use.\n"
    "• <code>/cleancommand admin</code> — delete only admin/mod commands.\n"
    "• <code>/cleancommand users</code> — delete only user commands.\n"
    "• <code>/keepcommand</code> — stop auto-deleting commands.\n\n"
    "<i>Only full admins can change this. Settings survive restarts.</i>"
)

COMMANDS = [
    ("cleancommand", "Auto-delete commands in this chat"),
    ("keepcommand", "Stop auto-deleting commands"),
]

ADMIN_COMMANDS = {
    "ban", "unban", "kick", "mute", "unmute", "warn", "unwarn", "resetwarn", "resetwarns", "warns",
    "promote", "fullpromote", "demote", "title", "settitle",
    "welcome", "setwelcome", "resetwelcome", "cleanwelcome",
    "goodbye", "setgoodbye", "resetgoodbye", "cleangoodbye", "setrules",
    "filter", "filters", "unfilter", "unfilterall",
    "setdelay", "editdelay", "mediadelay", "guard", "permit", "unpermit", "permitlist",
    "pin", "unpin", "unpinall",
    "lock", "unlock", "locks", "approve", "unapprove", "unapproveall",
    "setflood", "setfloodtimer", "floodmode", "clearflood",
    "nightmode", "nsfw", "wordfilter", "wf", "raid", "setlog", "unsetlog",
}

SELF_COMMANDS = {"cleancommand", "keepcommand"}
PURGE_COMMANDS = {"purge", "spurge", "del", "dly"}
_DELETE_DELAY = 0.5


async def clean_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only full-power admins can use this.</blockquote>"), reply_to=msg.message_id)
        return
    mode = ctx.args[0].lower() if ctx.args else "all"
    if mode not in ("all", "admin", "users"):
        await say(
            ctx,
            chat.id,
            T("<blockquote>Usage: <code>.cleancommand all</code> | <code>admin</code> | <code>users</code></blockquote>"),
            reply_to=msg.message_id,
        )
        return
    await dbase.clean_set(chat.id, enabled=True, mode=mode)
    await say(ctx, chat.id, T(f"<blockquote>🧹 Clean command enabled — mode: <b>{mode}</b>.</blockquote>"), reply_to=msg.message_id)


async def keep_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only full-power admins can use this.</blockquote>"), reply_to=msg.message_id)
        return
    await dbase.clean_set(chat.id, enabled=False, mode="off")
    await say(ctx, chat.id, T("<blockquote>🧹 Clean command disabled — commands will stay in chat.</blockquote>"), reply_to=msg.message_id)


async def _clean_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP) or user.is_bot:
        return

    text = (msg.text or msg.caption or "").lstrip()
    if not text or text[0] not in ("/", "."):
        return

    parts = text[1:].split()
    if not parts:
        return
    first = parts[0].split("@")[0].lower()
    if not first or first in SELF_COMMANDS or first in PURGE_COMMANDS:
        return

    cfg = await dbase.clean_get(chat.id)
    if not cfg or not cfg.get("enabled"):
        return

    mode = cfg.get("mode", "all")
    if mode == "all":
        should = True
    elif mode == "admin":
        should = first in ADMIN_COMMANDS
    elif mode == "users":
        should = first not in ADMIN_COMMANDS
    else:
        should = False

    if not should:
        return

    await asyncio.sleep(_DELETE_DELAY)
    try:
        await ctx.bot.delete_message(chat.id, msg.message_id)
    except TelegramError:
        pass


def register(app):
    dual_command(app, "cleancommand", clean_cmd, group_only=True, anon_right="delete_messages")
    dual_command(app, "keepcommand", keep_cmd, group_only=True, anon_right="delete_messages")
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION) & filters.ChatType.GROUPS,
            _clean_watcher,
        ),
        group=config.CLEANCMD_GROUP,
    )
