"""User Info & ID module (/id, text-only /info without image, /settag, /setbio)."""
from __future__ import annotations

import asyncio
import logging

from telegram import MessageOriginChannel, MessageOriginChat, Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, mention, resolve_target, say
from modules.roleassign import get_role_name, is_genin

log = logging.getLogger("userinfo")

HELP_TXT = (
    "<b>🪪 ID &amp; User Info</b>\n\n"
    "• <code>/id</code> [reply / @username] — show Chat ID, Your ID, Replied/Forwarded ID.\n"
    "• <code>/info</code> [reply / ID / @username] — show detailed text-only User Info Rich Panel (health bar, custom bio/tag, staff role, common groups, gban/gmute status).\n"
    "• <code>/settag</code> &amp; <code>/setbio</code> — set custom tag or bio for a user (Genin+ staff)."
)

COMMANDS = [
    ("id", "Get Chat ID and User IDs"),
    ("info", "Show detailed user info (text-only Rich Panel)"),
    ("settag", "Set a user's custom tag (Staff)"),
    ("setbio", "Set a user's custom bio (Staff)"),
]


async def _delete_later(bot, chat_id: int, message_id: int, delay: int):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramError:
        pass


async def id_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return

    lines = [
        f"• <b>Chat ID:</b> <code>{chat.id}</code>",
        f"• <b>Your ID:</b> <code>{user.id}</code>",
    ]
    reply = msg.reply_to_message
    if reply:
        origin = getattr(reply, "forward_origin", None)
        if isinstance(origin, (MessageOriginChannel, MessageOriginChat)):
            fchat = origin.chat
            lines.append(f"• <b>Forwarded Chat ID:</b> <code>{fchat.id}</code>")
        elif reply.from_user:
            lines.append(f"• <b>Replied User ID:</b> <code>{reply.from_user.id}</code> ({mention(reply.from_user)})")

    if ctx.args:
        target, _ = await resolve_target(update, ctx)
        if target:
            lines.append(f"• <b>Target ID:</b> <code>{target.id}</code> ({mention(target.id, target.first_name)})")

    sent = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "ID Lookup",
            "\n".join(lines),
            buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
            fallback_emoji="🪪",
        ),
        reply_to=msg.message_id,
    )
    if hasattr(sent, "message_id"):
        asyncio.create_task(_delete_later(ctx.bot, chat.id, sent.message_id, 180))


async def info_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Text-only User Information Rich Panel (no image sent)."""
    msg, chat, caller = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not caller:
        return

    target, _ = await resolve_target(update, ctx)
    if target:
        uid = target.id
        first_name = target.first_name
        username = target.username
        last_name = None
    else:
        uid = caller.id
        first_name = caller.first_name or str(caller.id)
        username = caller.username
        last_name = caller.last_name

    # Enrich via get_chat when possible (gets bio & last_name)
    bio = "No Bio Available"
    try:
        full = await ctx.bot.get_chat(uid)
        first_name = full.first_name or first_name
        last_name = getattr(full, "last_name", None) or last_name
        username = full.username or username
        if getattr(full, "bio", None):
            bio = full.bio
    except TelegramError:
        pass

    photo_count = 0
    try:
        photos = await ctx.bot.get_user_profile_photos(uid, limit=1)
        photo_count = photos.total_count
    except TelegramError:
        pass

    custom_doc = await dbase.get_user_custom_info(uid) or {}
    custom_bio = custom_doc.get("custom_bio") or "N/A"
    custom_title = custom_doc.get("custom_title") or "N/A"

    health = 100
    if not username:
        health -= 25
    if photo_count == 0:
        health -= 25
    if bio == "No Bio Available":
        health -= 20
    filled = health // 10
    health_bar = f"{'▰' * filled}{'▱' * (10 - filled)}"

    common_groups = await dbase.get_common_chat_count(uid)
    is_gb = await dbase.is_user_gbanned(uid)
    is_gm = await dbase.is_user_gmuted(uid)
    staff_role = get_role_name(uid)

    body = (
        f"➢ <b>ID:</b> <code>{uid}</code>\n"
        f"➢ <b>First Name:</b> <code>{esc(first_name)}</code>\n"
        f"➢ <b>Last Name:</b> <code>{esc(last_name or 'N/A')}</code>\n"
        f"➢ <b>Username:</b> {'@' + esc(username) if username else 'No Username'}\n"
        f"➢ <b>Mention:</b> {mention(uid, first_name)}\n"
        f"➢ <b>Staff Role:</b> <code>{esc(staff_role)}</code>\n"
        f"➢ <b>Bio:</b> <code>{esc(bio[:180])}</code>\n\n"
        f"➢ <b>Custom Bio:</b> <code>{esc(custom_bio)}</code>\n"
        f"➢ <b>Custom Tag:</b> <code>{esc(custom_title)}</code>\n"
        f"➢ <b>Profile Photos:</b> <code>{photo_count}</code>\n"
        f"➢ <b>Health:</b> <code>{health}%</code>\n"
        f"   {health_bar}\n\n"
        f"➢ <b>Common Groups:</b> <code>{common_groups}</code>\n"
        f"➢ <b>Globally Banned:</b> <code>{'Yes' if is_gb else 'No'}</code>\n"
        f"➢ <b>Globally Muted:</b> <code>{'Yes' if is_gm else 'No'}</code>"
    )

    panel = rp.RichPanel(
        blocks=[
            rp.quote("User Information", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="👤"),
            rp.para(body),
            rp.divider(),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def settag_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_genin(user.id):
        return
    target, extra = await resolve_target(update, ctx)
    tag = " ".join(extra).strip()
    if not target or not tag:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Usage: <code>/settag &lt;user_id|@username&gt; &lt;tag&gt;</code> or reply with <code>/settag &lt;tag&gt;</code></blockquote>"),
            reply_to=msg.message_id,
        )
        return
    await dbase.save_user_info(target.id, custom_title=tag[:64])
    await say(ctx, chat.id, T(f"<blockquote>✅ Custom tag set for {mention(target.id, target.first_name)}: <code>{esc(tag[:64])}</code></blockquote>"), reply_to=msg.message_id)


async def setbio_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_genin(user.id):
        return
    target, extra = await resolve_target(update, ctx)
    bio = " ".join(extra).strip()
    if not target or not bio:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Usage: <code>/setbio &lt;user_id|@username&gt; &lt;bio&gt;</code> or reply with <code>/setbio &lt;bio&gt;</code></blockquote>"),
            reply_to=msg.message_id,
        )
        return
    await dbase.save_user_info(target.id, custom_bio=bio[:200])
    await say(ctx, chat.id, T(f"<blockquote>✅ Custom bio set for {mention(target.id, target.first_name)}.</blockquote>"), reply_to=msg.message_id)


def register(app):
    dual_command(app, "id", id_cmd, group_only=False)
    dual_command(app, "info", info_cmd, group_only=False)
    dual_command(app, "settag", settag_cmd, group_only=False)
    dual_command(app, "setbio", setbio_cmd, group_only=False)
