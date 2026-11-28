"""Group Moderation & Anti-Raid module (Ban/Kick/Mute/Warn/Pin/Anti-Raid with Rich Panels)."""
from __future__ import annotations

import html
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ChatMemberHandler, ContextTypes

import config
import database as dbase
import replies
import rich_panel as rp
from common import (
    T,
    dual_command,
    is_full_admin,
    is_group_admin,
    mention,
    resolve_target,
    say,
)
from modules import logchannel

log = logging.getLogger("defender")

MOD_HELP_TXT = (
    "<b>⚖️ Group Moderation, Anti-Raid &amp; Admin Controls</b>\n"
    "Full admin moderation toolkit with interactive Rich Panel buttons.\n\n"
    "<b>Admin Promotion &amp; Demotion:</b>\n"
    "• <code>.promote [title]</code> — 3-page Rich Panel rights selector\n"
    "• <code>.fullpromote [title]</code> — promote with all available admin rights\n"
    "• <code>.demote</code> • <code>.title &lt;text&gt;</code> • <code>.admins</code>\n\n"
    "<b>Moderation &amp; Anti-Raid:</b>\n"
    "• <code>.ban</code> / <code>.unban</code> / <code>.kick</code>\n"
    "• <code>.mute [duration]</code> / <code>.unmute</code> — e.g. <code>.mute 30m</code>, <code>.mute 2h</code>\n"
    "• <code>.warn [reason]</code> / <code>.unwarn</code> / <code>.warns</code> / <code>.resetwarns</code>\n"
    "• <code>.pin</code> / <code>.unpin</code> • <code>.raid on|off</code>"
)

COMMANDS = [
    ("raid", "Toggle Anti-Raid join protection"),
    ("ban", "Ban a user from the group"),
    ("unban", "Unban a user from the group"),
    ("kick", "Kick a user from the group"),
    ("mute", "Mute a user (optional duration like 10m, 2h)"),
    ("unmute", "Unmute a user"),
    ("warn", "Warn a user (auto-mutes at warn limit)"),
    ("unwarn", "Remove latest warning from a user"),
    ("warns", "View a user's warnings"),
    ("resetwarns", "Clear all warnings for a user"),
    ("pin", "Pin replied message"),
    ("unpin", "Unpin replied message"),
]

_INVITE_RE = re.compile(r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/(?:\+|joinchat/)[\w-]+", re.IGNORECASE)
_LINK_RE = re.compile(
    r"(?:https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|\b[a-z0-9-]+\.(?:com|net|org|io|xyz|me|in|co|gg|ly|shop|site|online|click)\b)",
    re.IGNORECASE,
)
_DUR_RE = re.compile(r"^(\d+)\s*([smhd])$", re.IGNORECASE)
_mod_tokens: OrderedDict[str, dict] = OrderedDict()


def _new_token(info: dict) -> str:
    tok = secrets.token_hex(4)
    _mod_tokens[tok] = info
    while len(_mod_tokens) > 2000:
        _mod_tokens.popitem(last=False)
    return tok


def _parse_duration(raw: str) -> int | None:
    m = _DUR_RE.match((raw or "").strip())
    if not m:
        return None
    val, unit = int(m.group(1)), m.group(2).lower()
    return val * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]


async def _open_perms(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> ChatPermissions:
    try:
        c = await ctx.bot.get_chat(chat_id)
        if c.permissions:
            return c.permissions
    except TelegramError:
        pass
    return ChatPermissions(
        can_send_messages=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
    )


# ───────────────────────── ANTI-RAID WATCHER ─────────────────────────
async def _raid_join_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cm = update.chat_member
    if not cm or not cm.chat or cm.chat.type == ChatType.PRIVATE:
        return
    old_status = cm.old_chat_member.status
    new_status = cm.new_chat_member.status
    joined = old_status in (ChatMemberStatus.LEFT, ChatMemberStatus.BANNED) and new_status == ChatMemberStatus.MEMBER
    if not joined:
        return

    user = cm.new_chat_member.user
    if user.is_bot or await is_group_admin(ctx, cm.chat.id, user.id):
        return

    cfg = await dbase.cfg_get(cm.chat.id)
    if not cfg.get("raid_mode"):
        return

    try:
        await ctx.bot.ban_chat_member(
            cm.chat.id,
            user.id,
            until_date=datetime.now(timezone.utc) + timedelta(minutes=2),
        )
        log.info("[defender] raid mode kicked user=%s from chat=%s", user.id, cm.chat.id)
    except TelegramError as e:
        log.debug("[defender] raid kick failed: %s", e)


# ───────────────────────── COMMANDS ─────────────────────────
async def raid_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can toggle Anti-Raid Mode.</blockquote>"), reply_to=msg.message_id)
        return
    arg = ctx.args[0].lower() if ctx.args else ""
    if arg not in ("on", "off"):
        cfg = await dbase.cfg_get(chat.id)
        on = bool(cfg.get("raid_mode"))
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>🛡 Anti-Raid Mode is <b>{'ACTIVE 🔴' if on else 'OFF 🟢'}</b>.\nUsage: <code>.raid on</code> or <code>.raid off</code></blockquote>"),
            reply_to=msg.message_id,
        )
        return
    on = arg == "on"
    await dbase.cfg_set(chat.id, raid_mode=on)
    await say(
        ctx,
        chat.id,
        T(f"<blockquote>🛡 Anti-Raid Mode is now <b>{'ACTIVE 🔴' if on else 'OFF 🟢'}</b>.</blockquote>"),
        reply_to=msg.message_id,
    )


async def ban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, f"<blockquote>⚠️ {replies.pick('user_not_admin')}</blockquote>", reply_to=msg.message_id)
        return
    target, extra = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('no_target')}</blockquote>", reply_to=msg.message_id)
        return
    if await is_group_admin(ctx, chat.id, target.id):
        await say(ctx, chat.id, f"<blockquote>⚠️ {replies.pick('user_is_admin')}</blockquote>", reply_to=msg.message_id)
        return
    reason = " ".join(extra).strip()
    try:
        await ctx.bot.ban_chat_member(chat.id, target.id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Ban failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)
        return
    tok = _new_token({"chat": chat.id, "user": target.id, "name": target.first_name})
    reason_line = f"\nReason: <i>{html.escape(reason)}</i>" if reason else ""
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "User Banned",
            f"{mention(target.id, target.first_name)} was banned by {mention(user.id, user.first_name)}.{reason_line}\n<i>{replies.pick('ban_success', fancy=False)}</i>",
            buttons=[rp.row(rp.btn("Unban", f"def:unban:{tok}", style="success", icon=config.MODULE_EMOJI["moderation"]))],
            fallback_emoji="🔨",
        ),
        reply_to=msg.message_id,
    )
    await logchannel.log_action(
        ctx.bot, chat.id, "ban",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name, reason=reason,
    )


async def unban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can unban users.</blockquote>"), reply_to=msg.message_id)
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    try:
        await ctx.bot.unban_chat_member(chat.id, target.id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Unban failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)
        return
    await say(ctx, chat.id, T(f"<blockquote>🔓 {mention(target.id, target.first_name)} has been <b>unbanned</b>.</blockquote>"), reply_to=msg.message_id)
    await logchannel.log_action(
        ctx.bot, chat.id, "unban",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name,
    )


async def kick_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can kick users.</blockquote>"), reply_to=msg.message_id)
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    if await is_group_admin(ctx, chat.id, target.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Cannot kick an admin.</blockquote>"), reply_to=msg.message_id)
        return
    try:
        await ctx.bot.ban_chat_member(chat.id, target.id)
        await ctx.bot.unban_chat_member(chat.id, target.id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Kick failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)
        return
    await say(ctx, chat.id, T(f"<blockquote>👢 {mention(target.id, target.first_name)} was <b>kicked</b>.</blockquote>"), reply_to=msg.message_id)
    await logchannel.log_action(
        ctx.bot, chat.id, "kick",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name,
    )


async def mute_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can mute users.</blockquote>"), reply_to=msg.message_id)
        return
    target, extra = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    if await is_group_admin(ctx, chat.id, target.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Cannot mute an admin.</blockquote>"), reply_to=msg.message_id)
        return

    until = None
    dur_label = "indefinitely"
    if extra:
        secs = _parse_duration(extra[0])
        if secs:
            until = datetime.now(timezone.utc) + timedelta(seconds=secs)
            dur_label = f"for {extra[0]}"

    try:
        await ctx.bot.restrict_chat_member(
            chat.id,
            target.id,
            permissions=ChatPermissions(can_send_messages=False),
            until_date=until,
        )
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Mute failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)
        return
    tok = _new_token({"chat": chat.id, "user": target.id, "name": target.first_name})
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "User Muted",
            f"{mention(target.id, target.first_name)} was muted <b>{dur_label}</b> by {mention(user.id, user.first_name)}.",
            buttons=[rp.row(rp.btn("Unmute", f"def:unmute:{tok}", style="primary", icon=config.UNMUTE_ICON))],
            fallback_emoji="🔇",
        ),
        reply_to=msg.message_id,
    )
    await logchannel.log_action(
        ctx.bot, chat.id, "mute",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name, reason=dur_label,
    )


async def unmute_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can unmute users.</blockquote>"), reply_to=msg.message_id)
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    try:
        await ctx.bot.restrict_chat_member(chat.id, target.id, permissions=await _open_perms(ctx, chat.id))
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Unmute failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)
        return
    await say(ctx, chat.id, T(f"<blockquote>🔊 {mention(target.id, target.first_name)} has been <b>unmuted</b>.</blockquote>"), reply_to=msg.message_id)
    await logchannel.log_action(
        ctx.bot, chat.id, "unmute",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name,
    )


async def warn_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can warn users.</blockquote>"), reply_to=msg.message_id)
        return
    target, extra = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    if await is_group_admin(ctx, chat.id, target.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Cannot warn an admin.</blockquote>"), reply_to=msg.message_id)
        return

    reason = " ".join(extra).strip() or "Rule violation"
    cfg = await dbase.cfg_get(chat.id)
    limit = int(cfg.get("warn_limit", 3))
    count = await dbase.warn_add(chat.id, target.id, reason=reason)

    await logchannel.log_action(
        ctx.bot, chat.id, "warn",
        chat_title=chat.title or "", admin_id=user.id, admin_name=user.full_name,
        user_id=target.id, user_name=target.first_name, reason=f"{reason} ({count}/{limit})",
    )

    if count >= limit:
        await dbase.warn_reset(chat.id, target.id)
        try:
            await ctx.bot.restrict_chat_member(
                chat.id,
                target.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            tok = _new_token({"chat": chat.id, "user": target.id, "name": target.first_name})
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel(
                    "Max Warnings Reached — Muted",
                    f"{mention(target.id, target.first_name)} reached <b>{limit}/{limit}</b> warnings and was muted for 1 hour.\n"
                    f"Last reason: <i>{html.escape(reason)}</i>",
                    buttons=[rp.row(rp.btn("Unmute", f"def:unmute:{tok}", style="primary", icon=config.UNMUTE_ICON))],
                    fallback_emoji="🔇",
                ),
                reply_to=msg.message_id,
            )
        except TelegramError:
            pass
        return

    tok = _new_token({"chat": chat.id, "user": target.id, "name": target.first_name})
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            f"Warning {count}/{limit}",
            f"{mention(target.id, target.first_name)} has been warned.\nReason: <i>{html.escape(reason)}</i>",
            buttons=[rp.row(rp.btn("Remove Warn", f"def:unwarn:{tok}", style="success"))],
            fallback_emoji="⚠️",
        ),
        reply_to=msg.message_id,
    )


async def unwarn_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    remaining = await dbase.warn_remove(chat.id, target.id)
    await say(ctx, chat.id, T(f"<blockquote>✅ Removed 1 warning from {mention(target.id, target.first_name)}. Remaining: <b>{remaining}</b>.</blockquote>"), reply_to=msg.message_id)


async def warns_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    target, _ = await resolve_target(update, ctx)
    target_id, target_name = (target.id, target.first_name) if target else (user.id, user.first_name)
    doc = await dbase.warn_get(chat.id, target_id)
    count = int(doc.get("count", 0))
    reasons = doc.get("reasons") or []
    lines = [f"{i}. {html.escape(r.get('reason', 'No reason'))}" for i, r in enumerate(reasons[-5:], 1)]
    body = f"{mention(target_id, target_name)} has <b>{count}</b> warning(s)."
    if lines:
        body += "\n\n" + "\n".join(lines)
    await say(ctx, chat.id, T(f"<blockquote>{body}</blockquote>"), reply_to=msg.message_id)


async def resetwarns_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Reply to a user or provide ID/@username.</blockquote>"), reply_to=msg.message_id)
        return
    await dbase.warn_reset(chat.id, target.id)
    await say(ctx, chat.id, T(f"<blockquote>✅ Warnings reset for {mention(target.id, target.first_name)}.</blockquote>"), reply_to=msg.message_id)


async def pin_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        return
    if not msg.reply_to_message:
        await say(ctx, chat.id, T("<blockquote>Reply to a message to pin it.</blockquote>"), reply_to=msg.message_id)
        return
    try:
        await ctx.bot.pin_chat_message(chat.id, msg.reply_to_message.message_id)
        await say(ctx, chat.id, T("<blockquote>📌 Message pinned.</blockquote>"), reply_to=msg.message_id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Pin failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)


async def unpin_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        return
    try:
        if msg.reply_to_message:
            await ctx.bot.unpin_chat_message(chat.id, msg.reply_to_message.message_id)
        else:
            await ctx.bot.unpin_chat_message(chat.id)
        await say(ctx, chat.id, T("<blockquote>📌 Message unpinned.</blockquote>"), reply_to=msg.message_id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Unpin failed: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)


async def defender_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) < 3:
        await qy.answer()
        return
    action, tok = parts[1], parts[2]
    info = _mod_tokens.get(tok)
    if not info:
        await qy.answer("This button has expired.", show_alert=True)
        return
    chat_id = info["chat"]
    if not await is_group_admin(ctx, chat_id, qy.from_user.id):
        await qy.answer("Only admins can use this.", show_alert=True)
        return
    try:
        if action == "unmute":
            await ctx.bot.restrict_chat_member(chat_id, info["user"], permissions=await _open_perms(ctx, chat_id))
            await rp.edit_panel(
                qy,
                rp.quick_panel(
                    "User Unmuted",
                    f"{mention(info['user'], info['name'])} was unmuted by {mention(qy.from_user.id, qy.from_user.first_name)}.",
                    fallback_emoji="🔊",
                ),
            )
        elif action == "unban":
            await ctx.bot.unban_chat_member(chat_id, info["user"])
            await rp.edit_panel(
                qy,
                rp.quick_panel(
                    "User Unbanned",
                    f"{mention(info['user'], info['name'])} was unbanned by {mention(qy.from_user.id, qy.from_user.first_name)}.",
                    fallback_emoji="🔓",
                ),
            )
        elif action == "unwarn":
            rem = await dbase.warn_remove(chat_id, info["user"])
            await rp.edit_panel(
                qy,
                rp.quick_panel(
                    "Warning Removed",
                    f"Removed warning for {mention(info['user'], info['name'])} (remaining: <b>{rem}</b>).",
                    fallback_emoji="✅",
                ),
            )
        _mod_tokens.pop(tok, None)
        await qy.answer("Done ✅")
    except TelegramError as e:
        await qy.answer(f"Failed: {e}", show_alert=True)


def register(app):
    dual_command(app, "raid", raid_cmd, group_only=True, anon_right="delete_messages")
    dual_command(app, "ban", ban_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "unban", unban_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "kick", kick_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "mute", mute_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "unmute", unmute_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "warn", warn_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "unwarn", unwarn_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "warns", warns_cmd, group_only=True)
    dual_command(app, ["resetwarns", "resetwarn"], resetwarns_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "pin", pin_cmd, group_only=True, anon_right="pin_messages")
    dual_command(app, "unpin", unpin_cmd, group_only=True, anon_right="pin_messages")
    app.add_handler(CallbackQueryHandler(defender_cb, pattern=r"^def:"))
    app.add_handler(
        ChatMemberHandler(_raid_join_watcher, ChatMemberHandler.CHAT_MEMBER),
        group=config.DEFENDER_GROUP,
    )
