"""Group Announcements — live chat announcements for promotions, demotions, mutes, bans, and title changes."""
from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ChatMemberHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, is_group_admin, mention, say
from modules import logchannel

log = logging.getLogger("announcements")

HELP_TXT = (
    "<b>📢 Announcements</b>\n\n"
    "Automatically announces admin promotions, demotions, title changes, mutes, unmutes, bans, "
    "and unbans directly inside the group chat.\n\n"
    "• <code>/announcement</code> (or <code>.announcement</code>) — open Rich Panel toggle (Admins only)"
)

COMMANDS = [
    ("announcement", "Enable or disable group action announcements"),
]


def _announcement_panel(chat_id: int, enabled: bool) -> rp.RichPanel:
    if enabled:
        body = "📢 Announcements are currently <b>ENABLED</b> in this chat."
        btn = rp.btn("🔴 Disable Announcements", f"ann:off:{chat_id}", style="danger")
    else:
        body = "📢 Announcements are currently <b>DISABLED</b> in this chat."
        btn = rp.btn("🟢 Enable Announcements", f"ann:on:{chat_id}", style="success")
    return rp.RichPanel(
        blocks=[
            rp.quote("Group Announcements", emoji_id=config.MODULE_EMOJI["log channel"], fallback="📢"),
            rp.para(body),
            rp.divider(),
            rp.row(btn),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


async def announcement_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can toggle announcements.</blockquote>"), reply_to=msg.message_id)
        return
    enabled = await dbase.is_announcements_enabled(chat.id)
    await rp.send_panel(ctx, chat.id, _announcement_panel(chat.id, enabled), reply_to=msg.message_id)


async def announcement_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) != 3:
        await qy.answer()
        return
    action, chat_id = parts[1], int(parts[2])
    if not await is_group_admin(ctx, chat_id, qy.from_user.id):
        await qy.answer("❌ Only admins can change announcements.", show_alert=True)
        return

    chat_title = qy.message.chat.title if qy.message and qy.message.chat else str(chat_id)
    chat_username = qy.message.chat.username if qy.message and qy.message.chat else None

    if action == "on":
        await dbase.enable_announcements(chat_id, chat_title, chat_username)
        await rp.edit_panel(qy, _announcement_panel(chat_id, True))
        await qy.answer("Announcements enabled 🟢")
        await logchannel.log_action(
            ctx.bot, chat_id, "announcements_enabled",
            chat_title=chat_title or "", admin_id=qy.from_user.id, admin_name=qy.from_user.full_name,
        )
    elif action == "off":
        await dbase.disable_announcements(chat_id)
        await rp.edit_panel(qy, _announcement_panel(chat_id, False))
        await qy.answer("Announcements disabled 🔴")
        await logchannel.log_action(
            ctx.bot, chat_id, "announcements_disabled",
            chat_title=chat_title or "", admin_id=qy.from_user.id, admin_name=qy.from_user.full_name,
        )


async def announce_member_update(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    cmu = update.chat_member
    if not cmu or cmu.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return
    chat_id = cmu.chat.id
    from_user = cmu.from_user
    old = cmu.old_chat_member
    new = cmu.new_chat_member
    target = new.user if new else None
    if not from_user or not target:
        return
    if from_user.id == ctx.bot.id:
        return

    if not await dbase.is_announcements_enabled(chat_id):
        return

    old_s = old.status if old else None
    new_s = new.status if new else None
    old_title = getattr(old, "custom_title", None)
    new_title = getattr(new, "custom_title", None)

    actor_m = mention(from_user)
    target_m = mention(target)
    text = None

    # Promotion
    if old_s in (ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED) and new_s in (
        ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER
    ):
        if new_title:
            text = f"👑 {target_m} was promoted by {actor_m} with the title <code>{esc(new_title)}</code>."
        else:
            text = f"👑 {target_m} was promoted by {actor_m}."
    # Demotion
    elif old_s in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER) and new_s in (
        ChatMemberStatus.MEMBER, ChatMemberStatus.BANNED
    ):
        if new_s == ChatMemberStatus.MEMBER:
            text = f"⬇️ {target_m} was demoted by {actor_m}."
        else:
            text = f"🔨 {target_m} was demoted and banned by {actor_m}."
    # Unmute / Mute
    elif old_s == ChatMemberStatus.RESTRICTED and new_s == ChatMemberStatus.MEMBER:
        text = f"🔊 {target_m} was unmuted by {actor_m}."
    elif new_s == ChatMemberStatus.RESTRICTED and getattr(new, "is_member", False):
        text = f"🔇 {target_m} was muted by {actor_m}."
    # Admin Title Change
    elif old_s in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER) and new_s in (
        ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER
    ):
        if old_title != new_title:
            if new_title is None:
                text = f"🏷 {target_m}'s title was removed by {actor_m}.\nOld title: <code>{esc(old_title)}</code>"
            elif old_title is None:
                text = f"🏷 {target_m}'s title was set by {actor_m}.\nNew title: <code>{esc(new_title)}</code>"
            else:
                text = (
                    f"🏷 {target_m}'s title was changed by {actor_m}.\n"
                    f"Old: <code>{esc(old_title)}</code> → New: <code>{esc(new_title)}</code>"
                )
    # Ban / Unban
    elif new_s == ChatMemberStatus.BANNED:
        text = f"🔨 {target_m} was banned by {actor_m}."
    elif old_s == ChatMemberStatus.BANNED and new_s != ChatMemberStatus.BANNED:
        text = f"🔓 {target_m} was unbanned by {actor_m}."

    if text:
        try:
            await say(ctx, chat_id, T(f"<blockquote>{text}</blockquote>"))
        except TelegramError:
            pass


def register(app):
    dual_command(app, "announcement", announcement_cmd, group_only=True, anon_verify=True)
    app.add_handler(CallbackQueryHandler(announcement_cb, pattern=r"^ann:"))
    app.add_handler(
        ChatMemberHandler(announce_member_update, ChatMemberHandler.CHAT_MEMBER),
        group=config.ANNOUNCEMENTS_GROUP,
    )
