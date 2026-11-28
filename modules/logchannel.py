"""Log Channel — sends group activity logs to a linked channel (owner-only setup)."""
from __future__ import annotations

import asyncio
import html
import logging
import time

from telegram import MessageOriginChannel, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import NetworkError, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ChatJoinRequestHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import database as dbase
from common import T, dual_command, is_bot_owner, say

log = logging.getLogger("logchannel")

HELP_TXT = (
    "📋 <b>Log Channel</b>\n\n"
    "Automatically log group moderation &amp; activity to a linked channel.\n\n"
    "<b>Setup (run in your log channel):</b>\n"
    "1. Add me to your log channel as admin (with post rights)\n"
    "2. Run <code>/setlog</code> (or <code>.setlog</code>) in the channel\n"
    "3. Forward my reply to the group you want to log\n\n"
    "<b>Commands:</b>\n"
    "• <code>/setlog</code> — setup (run in channel)\n"
    "• <code>/unsetlog</code> — remove log link\n"
    "• <code>/logchannel</code> — show current linked channel\n\n"
    "<i>🔒 Only the group owner can link/unlink the log channel.</i>"
)

COMMANDS = [
    ("setlog", "Setup log channel (run in channel)"),
    ("unsetlog", "Remove log channel link"),
    ("logchannel", "Show current log channel"),
]

_pending_setup: dict[tuple[int, int], float] = {}
_BG_TASKS: set[asyncio.Task] = set()


def _cleanup_pending():
    now = time.time()
    for k in list(_pending_setup.keys()):
        if now - _pending_setup[k] > 1800:
            _pending_setup.pop(k, None)


def _esc(s) -> str:
    return "" if s is None else html.escape(str(s))


def _user_line(label: str, uid, uname) -> str:
    return f"<b>{label}:</b> {_esc(uname) if uname else 'Unknown'} (ID: <code>{uid}</code>)"


def _chat_line(chat) -> str:
    return f"<b>Chat:</b> {_esc(chat.title) if chat.title else 'Unknown'}"


def _msg_link(chat, message_id) -> str | None:
    if not chat or not message_id:
        return None
    if getattr(chat, "username", None):
        return f"https://t.me/{chat.username}/{message_id}"
    cid = str(chat.id)
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


async def _send_log_bg(bot, channel_id: int, text: str):
    for attempt in range(3):
        try:
            await bot.send_message(
                channel_id,
                f"<blockquote>{text}</blockquote>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            return
        except (TimedOut, NetworkError):
            await asyncio.sleep(2 * (attempt + 1))
        except TelegramError as e:
            log.debug("[logchannel] send to %s failed: %s", channel_id, e)
            return


async def send_log(bot, chat_id: int, text: str):
    try:
        cfg = await dbase.logchannel_get(chat_id)
    except Exception:
        return
    if not cfg or not cfg.get("channel_id"):
        return
    task = asyncio.create_task(_send_log_bg(bot, int(cfg["channel_id"]), text))
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


async def log_action(
    bot,
    chat_id: int,
    action: str,
    *,
    chat_title: str = "",
    admin_id=None,
    admin_name=None,
    user_id=None,
    user_name=None,
    reason: str = "",
    message_link: str = "",
    extra_lines: list[str] | None = None,
    footer: str = "",
):
    lines = [f"<b>#{action.upper()}:</b>"]
    if chat_title:
        lines.append(f"<b>Chat:</b> {_esc(chat_title)}")
    if admin_id is not None:
        lines.append(_user_line("Admin", admin_id, admin_name))
    if user_id is not None:
        lines.append(_user_line("User", user_id, user_name))
    if message_link:
        lines.append(f'<b>Message link:</b> <a href="{_esc(message_link)}">link</a>')
    if reason:
        lines.append(f"<b>Reason:</b> {_esc(reason)}")
    if extra_lines:
        lines.extend(extra_lines)
    if footer:
        lines.append(_esc(footer))
    await send_log(bot, chat_id, "\n".join(lines))


# ─────────────────────────── COMMANDS ───────────────────────────
async def setlog_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return

    if chat.type == ChatType.CHANNEL:
        try:
            bm = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
        except TelegramError:
            return
        if bm.status != ChatMemberStatus.ADMINISTRATOR:
            await ctx.bot.send_message(chat.id, "⚠️ Make me an admin here first (with post rights), then try again.")
            return
        setup_msg = await ctx.bot.send_message(
            chat.id,
            "<b>🔗 Log Channel Setup</b>\n\n"
            "Forward this message to the group where you want logs.\n\n"
            "<i>🔒 Only the group owner can complete the setup.</i>",
            parse_mode=ParseMode.HTML,
        )
        _cleanup_pending()
        _pending_setup[(chat.id, setup_msg.message_id)] = time.time()
        return

    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        await say(
            ctx,
            chat.id,
            T(
                "<blockquote>⚠️ Run <code>/setlog</code> in your <b>log channel</b> "
                "(add me as admin there first), then forward my reply to this group.\n\n"
                "🔒 <b>Only the group owner</b> can complete the setup.</blockquote>"
            ),
            reply_to=msg.message_id,
        )


async def unsetlog_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return

    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        user = update.effective_user
        if not user:
            return
        if not is_bot_owner(user.id):
            try:
                m = await ctx.bot.get_chat_member(chat.id, user.id)
            except TelegramError:
                return
            if m.status != ChatMemberStatus.OWNER:
                await say(ctx, chat.id, T("<blockquote>🔒 Only the group owner can remove the log channel.</blockquote>"), reply_to=msg.message_id)
                return
        removed = await dbase.logchannel_unset(chat.id)
        txt = "✅ Log channel removed for this group." if removed else "ℹ️ No log channel set for this group."
        await say(ctx, chat.id, T(f"<blockquote>{txt}</blockquote>"), reply_to=msg.message_id)
        return

    if chat.type == ChatType.CHANNEL:
        n = await dbase.logchannel_unset_by_channel(chat.id)
        await ctx.bot.send_message(chat.id, f"✅ Removed log setup for <b>{n}</b> group(s).", parse_mode=ParseMode.HTML)


async def logchannel_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return

    if chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        cfg = await dbase.logchannel_get(chat.id)
        if not cfg or not cfg.get("channel_id"):
            await say(
                ctx,
                chat.id,
                T("<blockquote>ℹ️ No log channel set for this group.\nRun <code>/setlog</code> in a channel to set one up.</blockquote>"),
                reply_to=msg.message_id,
            )
            return
        await say(
            ctx,
            chat.id,
            T(
                f"<blockquote>📋 <b>Log Channel</b>\n\n"
                f"Group: <b>{_esc(chat.title or 'this group')}</b>\n"
                f"Channel: <b>{_esc(cfg.get('channel_name') or 'Unknown')}</b>\n"
                f"Channel ID: <code>{cfg['channel_id']}</code></blockquote>"
            ),
            reply_to=msg.message_id,
        )
        return

    if chat.type == ChatType.CHANNEL:
        groups = await dbase.logchannel_groups_for_channel(chat.id)
        if not groups:
            await ctx.bot.send_message(chat.id, "ℹ️ No groups are linked to this channel.")
            return
        lines = ["📋 <b>Groups linked to this channel:</b>", ""]
        for g in groups:
            lines.append(f"• {_esc(g.get('chat_title') or 'Unknown')} (<code>{g['chat_id']}</code>)")
        await ctx.bot.send_message(chat.id, "\n".join(lines), parse_mode=ParseMode.HTML)


# ─────────────────────────── AUTO-LOGGERS ───────────────────────────
async def _service_logger(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    cfg = await dbase.logchannel_get(chat.id)
    if not cfg or not cfg.get("channel_id"):
        return

    if msg.pinned_message:
        actor = update.effective_user
        link = _msg_link(chat, msg.pinned_message.message_id)
        lines = ["<b>#PIN:</b>", _chat_line(chat)]
        if actor and not actor.is_bot:
            lines.append(_user_line("Admin", actor.id, actor.full_name))
        lines.append(f'A new message has been <a href="{link}">pinned</a>.' if link else "A new message has been pinned.")
        await send_log(ctx.bot, chat.id, "\n".join(lines))
        return

    if msg.new_chat_photo or msg.delete_chat_photo or getattr(msg, "chat_background_set", None):
        actor = update.effective_user
        lines = ["<b>#PHOTO:</b>", _chat_line(chat)]
        if actor and not actor.is_bot:
            lines.append(_user_line("Admin", actor.id, actor.full_name))
        if msg.new_chat_photo:
            lines.append("Chat photo was changed.")
        elif msg.delete_chat_photo:
            lines.append("Chat photo was removed.")
        else:
            lines.append("Chat background was changed.")
        await send_log(ctx.bot, chat.id, "\n".join(lines))
        return

    if msg.new_chat_title:
        actor = update.effective_user
        lines = ["<b>#TITLE:</b>", _chat_line(chat), f"<b>New title:</b> {_esc(msg.new_chat_title)}"]
        if actor and not actor.is_bot:
            lines.append(_user_line("Admin", actor.id, actor.full_name))
        await send_log(ctx.bot, chat.id, "\n".join(lines))
        return

    if msg.left_chat_member:
        u = msg.left_chat_member
        lines = ["<b>#LEAVE:</b>", _chat_line(chat), _user_line("User", u.id, u.full_name), f"{_esc(u.full_name)} left the chat."]
        await send_log(ctx.bot, chat.id, "\n".join(lines))


async def _chat_member_logger(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cmu = update.chat_member
    if not cmu or cmu.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat = cmu.chat
    cfg = await dbase.logchannel_get(chat.id)
    if not cfg or not cfg.get("channel_id"):
        return

    actor = cmu.from_user
    if actor and actor.id == ctx.bot.id:
        return

    old_s = cmu.old_chat_member.status
    new = cmu.new_chat_member
    new_s = new.status
    target = new.user
    admin_id = actor.id if actor else None
    admin_name = actor.full_name if actor else None

    lines = None
    if new_s == ChatMemberStatus.BANNED and old_s != ChatMemberStatus.BANNED:
        lines = ["<b>#BAN:</b>", _chat_line(chat)]
        if admin_id:
            lines.append(_user_line("Admin", admin_id, admin_name))
        lines.append(_user_line("User", target.id, target.full_name))
    elif old_s == ChatMemberStatus.BANNED and new_s != ChatMemberStatus.BANNED:
        lines = ["<b>#UNBAN:</b>", _chat_line(chat)]
        if admin_id:
            lines.append(_user_line("Admin", admin_id, admin_name))
        lines.append(_user_line("User", target.id, target.full_name))
    elif old_s in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED) and new_s == ChatMemberStatus.ADMINISTRATOR:
        lines = ["<b>#PROMOTE:</b>", _chat_line(chat)]
        if admin_id:
            lines.append(_user_line("Admin", admin_id, admin_name))
        lines.append(_user_line("User", target.id, target.full_name))
    elif old_s == ChatMemberStatus.ADMINISTRATOR and new_s in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
        lines = ["<b>#DEMOTE:</b>", _chat_line(chat)]
        if admin_id:
            lines.append(_user_line("Admin", admin_id, admin_name))
        lines.append(_user_line("User", target.id, target.full_name))
    elif new_s == ChatMemberStatus.RESTRICTED and not getattr(new, "can_send_messages", True) and old_s != ChatMemberStatus.RESTRICTED:
        lines = ["<b>#MUTE:</b>", _chat_line(chat)]
        if admin_id:
            lines.append(_user_line("Admin", admin_id, admin_name))
        lines.append(_user_line("User", target.id, target.full_name))
    elif new_s == ChatMemberStatus.MEMBER and old_s in (ChatMemberStatus.LEFT, ChatMemberStatus.RESTRICTED):
        lines = ["<b>#WELCOME:</b>", _chat_line(chat)]
        lines.append(_user_line("User", target.id, target.full_name))
        if cmu.invite_link and cmu.invite_link.creator:
            lines.append(_user_line("Invitelink from", cmu.invite_link.creator.id, cmu.invite_link.creator.full_name))
            lines.append(f"<b>Invitelink name:</b> {_esc(cmu.invite_link.name or 'None')}")
        if admin_id and admin_id != target.id:
            lines.append(_user_line("Approved by", admin_id, admin_name))
        else:
            lines.append("User joined the chat.")

    if lines:
        await send_log(ctx.bot, chat.id, "\n".join(lines))


async def _join_request_logger(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req or req.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat = req.chat
    cfg = await dbase.logchannel_get(chat.id)
    if not cfg or not cfg.get("channel_id"):
        return
    user = req.from_user
    lines = ["<b>#JOINREQUEST:</b>", _chat_line(chat), _user_line("User", user.id, user.full_name)]
    if req.invite_link and req.invite_link.creator:
        c = req.invite_link.creator
        lines.append(_user_line("Invitelink from", c.id, c.full_name))
        lines.append(f"<b>Invitelink name:</b> {_esc(req.invite_link.name or 'None')}")
    lines.append("User has requested to join the chat.")
    await send_log(ctx.bot, chat.id, "\n".join(lines))


async def _forward_detector(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    origin = msg.forward_origin
    if not isinstance(origin, MessageOriginChannel):
        return
    key = (origin.chat.id, origin.message_id)
    if key not in _pending_setup:
        return

    if not is_bot_owner(user.id):
        try:
            m = await ctx.bot.get_chat_member(chat.id, user.id)
        except TelegramError:
            return
        if m.status != ChatMemberStatus.OWNER:
            await say(ctx, chat.id, T("<blockquote>🔒 Only the <b>group owner</b> can set up the log channel.</blockquote>"), reply_to=msg.message_id)
            return

    channel_id = origin.chat.id
    channel_name = origin.chat.title or "Log Channel"
    try:
        await dbase.logchannel_set(chat.id, channel_id, channel_name, user.id, chat_title=chat.title or "")
    except Exception as e:
        log.error("[logchannel] db write failed: %s", e)
        await say(ctx, chat.id, T("<blockquote>⚠️ Couldn't save. Try again.</blockquote>"), reply_to=msg.message_id)
        return

    _pending_setup.pop(key, None)
    await say(
        ctx,
        chat.id,
        T(
            f"<blockquote>✅ <b>Log channel set!</b>\n\n"
            f"📢 All activity in <b>{_esc(chat.title or 'this group')}</b> "
            f"will now be logged to <b>{_esc(channel_name)}</b>.</blockquote>"
        ),
        reply_to=msg.message_id,
    )


def register(app: Application):
    dual_command(app, "setlog", setlog_cmd)
    dual_command(app, "unsetlog", unsetlog_cmd)
    dual_command(app, "logchannel", logchannel_cmd)

    app.add_handler(
        MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(r"^[/\.]setlog(@\w+)?$"), setlog_cmd),
        group=config.LOGCHANNEL_POST_GROUP,
    )
    app.add_handler(
        MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(r"^[/\.]unsetlog(@\w+)?$"), unsetlog_cmd),
        group=config.LOGCHANNEL_POST_GROUP,
    )
    app.add_handler(
        MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(r"^[/\.]logchannel(@\w+)?$"), logchannel_cmd),
        group=config.LOGCHANNEL_POST_GROUP,
    )
    app.add_handler(
        MessageHandler(filters.FORWARDED & filters.ChatType.GROUPS, _forward_detector),
        group=config.LOGCHANNEL_FWD_GROUP,
    )
    app.add_handler(
        MessageHandler(filters.StatusUpdate.ALL & filters.ChatType.GROUPS, _service_logger),
        group=config.LOGCHANNEL_EVENT_GROUP,
    )
    app.add_handler(
        ChatMemberHandler(_chat_member_logger, ChatMemberHandler.CHAT_MEMBER),
        group=config.LOGCHANNEL_EVENT_GROUP,
    )
    app.add_handler(
        ChatJoinRequestHandler(_join_request_logger),
        group=config.LOGCHANNEL_EVENT_GROUP,
    )
