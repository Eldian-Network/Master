"""Tag All (/tagall, /etagall, @all, @eall, /cancel) — flood-safe admin mentioner."""
from __future__ import annotations

import asyncio
import logging
import random
import re

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

import database as dbase
import replies
from common import T, dual_command, esc, is_group_admin, mention, say

log = logging.getLogger("tagall")

EMOJIS = [
    "👍", "👋", "🙏", "🤝", "💪", "❤️", "🔥", "⚡", "🌟", "🎉", "✨", "🎊", "🎁", "🎈", "🎯", "🏆",
    "🥇", "🏅", "🔔", "📢", "💖", "💎", "🚀", "🎶", "🎵", "🎤", "🎧", "🥳", "😎", "😁", "🙌", "👏",
    "🤩", "🎮", "📌", "📝", "📊", "💡", "🔑", "🔗", "🕹️", "💰", "🎀", "📈", "⏳", "⏰", "🕺", "💃",
    "🛡️", "🎗️", "🖥️", "🛠️", "💼",
]

HELP_TXT = (
    "<b>🔄 Tag All</b>\n\n"
    "• <code>/tagall &lt;text&gt;</code> or <code>@all &lt;text&gt;</code> — mention active group members by name.\n"
    "• <code>/etagall &lt;text&gt;</code> or <code>@eall &lt;text&gt;</code> — mention members using random emojis.\n"
    "• Reply to a message with <code>/tagall</code> or <code>/etagall</code> to tag on that reply.\n"
    "• <code>/cancel</code> — stop an ongoing tagall process."
)

COMMANDS = [
    ("tagall", "Mention active group members (Admins)"),
    ("etagall", "Mention group members with emojis (Admins)"),
    ("cancel", "Stop ongoing tagall process (Admins)"),
]

_active_chats: set[int] = set()


async def _collect_targets(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> list[dict]:
    by_id: dict[int, dict] = {}
    try:
        for m in await dbase.get_group_members_from_db(chat_id, limit=500):
            if not m.get("is_bot"):
                by_id[m["user_id"]] = m
    except Exception:
        pass
    try:
        for a in await ctx.bot.get_chat_administrators(chat_id):
            if not a.user.is_bot:
                by_id[a.user.id] = {"user_id": a.user.id, "first_name": a.user.first_name or "User"}
    except TelegramError:
        pass
    return list(by_id.values())


async def _run_tagall(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    emoji_mode: bool,
    header: str,
    reply_to_id: int | None,
):
    try:
        members = await _collect_targets(ctx, chat_id)
        if not members:
            await say(ctx, chat_id, T("<blockquote>No tracked active members found in this group yet.</blockquote>"))
            return

        batch: list[str] = []
        for m in members:
            if chat_id not in _active_chats:
                break
            if emoji_mode:
                batch.append(f'<a href="tg://user?id={m["user_id"]}">{random.choice(EMOJIS)}</a>')
            else:
                batch.append(mention(m["user_id"], m["first_name"]))

            if len(batch) == 5:
                txt = (f"{esc(header)}\n" if header else "") + ", ".join(batch)
                try:
                    await say(ctx, chat_id, txt, reply_to=reply_to_id)
                except (Forbidden, RetryAfter):
                    log.warning("tagall: stopped early in %s due to permission/flood limit", chat_id)
                    return
                except TelegramError:
                    pass
                batch.clear()
                await asyncio.sleep(5)

        if batch and chat_id in _active_chats:
            txt = (f"{esc(header)}\n" if header else "") + ", ".join(batch)
            try:
                await say(ctx, chat_id, txt, reply_to=reply_to_id)
            except TelegramError:
                pass
    finally:
        _active_chats.discard(chat_id)


async def tagall_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('group_only')}</blockquote>", reply_to=msg.message_id)
        return
    if not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, f"<blockquote>{replies.pick('user_not_admin')}</blockquote>", reply_to=msg.message_id)
        return
    if chat.id in _active_chats:
        await say(ctx, chat.id, T("<blockquote>A tagall is already running. Use <code>/cancel</code> to stop it.</blockquote>"), reply_to=msg.message_id)
        return

    raw = (msg.text or msg.caption or "").strip()
    parts = raw.split(None, 1)
    cmd_head = parts[0].lstrip("/.@").split("@")[0].lower()
    emoji_mode = cmd_head in ("etagall", "eall")
    text_arg = parts[1].strip() if len(parts) > 1 else ""

    if text_arg and msg.reply_to_message:
        await say(ctx, chat.id, T("<blockquote>Provide either text OR a reply, not both!</blockquote>"), reply_to=msg.message_id)
        return
    if not text_arg and not msg.reply_to_message:
        await say(ctx, chat.id, T("<blockquote>Reply to a message or provide text to mention members.</blockquote>"), reply_to=msg.message_id)
        return

    reply_to_id = msg.reply_to_message.message_id if msg.reply_to_message else None
    _active_chats.add(chat.id)
    ctx.application.create_task(_run_tagall(ctx, chat.id, emoji_mode, text_arg, reply_to_id))


async def cancel_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if chat.id not in _active_chats:
        await say(ctx, chat.id, T("<blockquote>No ongoing mention process to cancel.</blockquote>"), reply_to=msg.message_id)
        return
    if not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, f"<blockquote>{replies.pick('user_not_admin')}</blockquote>", reply_to=msg.message_id)
        return
    _active_chats.discard(chat.id)
    await say(ctx, chat.id, T("<blockquote>✅ Mentioning process stopped.</blockquote>"), reply_to=msg.message_id)


def register(app):
    dual_command(app, ["tagall", "etagall"], tagall_cmd, group_only=False, anon_verify=True)
    dual_command(app, "cancel", cancel_cmd, group_only=True, anon_verify=True)
    app.add_handler(
        MessageHandler(filters.Regex(re.compile(r"^@(?:all|eall)(?:\s|$)", re.I)) & filters.ChatType.GROUPS, tagall_cmd)
    )
