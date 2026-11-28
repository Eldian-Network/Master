"""Admin Promotion & Demotion with Maki-style 3-page Rich Panel rights selector.

Matches the 3-page 2x2 coloured Rich Panel layout:
  * Quote header: Select Admin Rights for <Target> / Page X/3
  * 2x2 toggle grid per page: Green (success) = ON, Red (danger) = OFF
  * Navigation row: Previous / Next (Blue primary)
  * Action row: Confirm (Green success) / Cancel (Red danger)
"""
from __future__ import annotations

import inspect
import logging
import secrets
from collections import OrderedDict

from telegram import Bot, ChatPermissions, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import replies
import rich_panel as rp
from common import (
    T,
    dual_command,
    esc,
    is_bot_owner,
    mention,
    resolve_target,
    say,
)
from modules import nsfw

log = logging.getLogger("admin")

HELP_TXT = (
    "<b>👑 Admin Promotion &amp; Demotion</b>\n"
    "• <code>.promote [title]</code> (reply, ID, or @username) — open 3-page Rich Panel rights selector\n"
    "• <code>.fullpromote [title]</code> — promote immediately with all available admin rights\n"
    "• <code>.demote</code> — strip all admin rights from an administrator\n"
    "• <code>.title &lt;text&gt;</code> — set custom admin title (max 16 chars)\n"
    "• <code>.admins</code> — list group owner and administrators"
)

COMMANDS = [
    ("promote", "Promote a user via 3-page Rich Panel rights selector"),
    ("fullpromote", "Promote a user with all admin rights"),
    ("demote", "Demote an admin to regular member"),
    ("title", "Set an admin's custom title"),
    ("admins", "List group owner and administrators"),
]

# All 12 Telegram group admin rights split across 3 pages (4 per page -> 2x2 grid)
RIGHT_PAGES: list[list[tuple[str, str]]] = [
    [
        ("can_change_info", "Change Info"),
        ("can_delete_messages", "Delete Msgs"),
        ("can_invite_users", "Invite Users"),
        ("can_restrict_members", "Ban Users"),
    ],
    [
        ("can_pin_messages", "Pin Msgs"),
        ("can_manage_video_chats", "Video Chats"),
        ("can_promote_members", "Add Admins"),
        ("is_anonymous", "Anonymous"),
    ],
    [
        ("can_manage_topics", "Manage Topics"),
        ("can_post_stories", "Post Stories"),
        ("can_edit_stories", "Edit Stories"),
        ("can_delete_stories", "Delete Stories"),
    ],
]

ALL_RIGHT_KEYS: tuple[str, ...] = tuple(k for page in RIGHT_PAGES for k, _ in page)
_PROMOTE_SIG_PARAMS: set[str] = set(inspect.signature(Bot.promote_chat_member).parameters)

# Default pre-selected rights when /promote opens (matches screenshot: Delete Msgs + Invite Users ON)
DEFAULT_SELECTED_RIGHTS: dict[str, bool] = {
    k: (k in {"can_delete_messages", "can_invite_users"}) for k in ALL_RIGHT_KEYS
}

FULL_PROMOTE_RIGHTS: dict[str, bool] = {
    k: (k != "is_anonymous") for k in ALL_RIGHT_KEYS
}

DEMOTE_RIGHTS: dict[str, bool] = {
    "is_anonymous": False,
    "can_manage_chat": False,
    "can_delete_messages": False,
    "can_manage_video_chats": False,
    "can_restrict_members": False,
    "can_promote_members": False,
    "can_change_info": False,
    "can_invite_users": False,
    "can_pin_messages": False,
    "can_manage_topics": False,
    "can_post_stories": False,
    "can_edit_stories": False,
    "can_delete_stories": False,
    "can_post_messages": False,
    "can_edit_messages": False,
    "can_manage_direct_messages": False,
    "can_manage_tags": False,
}

_sessions: OrderedDict[str, dict] = OrderedDict()


def _new_token(info: dict) -> str:
    tok = secrets.token_hex(4)
    _sessions[tok] = info
    while len(_sessions) > 2000:
        _sessions.popitem(last=False)
    return tok


def _filter_promote_kwargs(rights: dict[str, bool]) -> dict[str, bool]:
    """Keep only kwargs accepted by the installed PTB Bot.promote_chat_member."""
    return {k: bool(v) for k, v in rights.items() if k in _PROMOTE_SIG_PARAMS}


async def _can_promote_caller(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    try:
        m = await ctx.bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    if m.status == ChatMemberStatus.OWNER:
        return True
    return m.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(m, "can_promote_members", False))


async def _get_bot_rights(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int):
    me = ctx.application.bot_data.get("me")
    bot_id = me.id if me else ctx.bot.id
    try:
        return await ctx.bot.get_chat_member(chat_id, bot_id)
    except TelegramError:
        return None


def _cap_rights_to_bot(desired: dict[str, bool], bot_member) -> dict[str, bool]:
    """Never request a right the bot itself does not possess (prevents RIGHT_FORBIDDEN)."""
    capped = dict(desired)
    if not bot_member or bot_member.status == ChatMemberStatus.OWNER:
        return capped
    for key in ALL_RIGHT_KEYS:
        if key == "is_anonymous":
            continue
        if capped.get(key) and not bool(getattr(bot_member, key, False)):
            capped[key] = False
    return capped


def _rights_from_member(member) -> dict[str, bool]:
    """Read current rights from an existing ChatMemberAdministrator."""
    return {k: bool(getattr(member, k, False)) for k in ALL_RIGHT_KEYS}


def _invalidate_admin_caches(chat_id: int) -> None:
    nsfw._admin_cache.pop(chat_id, None)


# ───────────────────────── RICH PANELS ─────────────────────────
def _select_rights_panel(token: str, info: dict) -> rp.RichPanel:
    """3-page 2x2 Maki-style Admin Rights selector panel."""
    total_pages = len(RIGHT_PAGES)
    page_idx = int(info.get("page", 0)) % total_pages
    page_fields = RIGHT_PAGES[page_idx]
    rights: dict[str, bool] = info["rights"]
    target_name = esc(info["target_name"])

    rows: list[rp.ButtonRow] = []
    pair: list[rp.PanelButton] = []
    for field_name, label in page_fields:
        is_on = bool(rights.get(field_name))
        pair.append(
            rp.btn(
                label,
                f"adm:tog:{token}:{field_name}",
                style="success" if is_on else "danger",
            )
        )
        if len(pair) == 2:
            rows.append(rp.ButtonRow(buttons=pair))
            pair = []
    if pair:
        rows.append(rp.ButtonRow(buttons=pair))

    prev_page = (page_idx - 1) % total_pages
    next_page = (page_idx + 1) % total_pages

    rows.append(
        rp.row(
            rp.btn("Previous", f"adm:page:{token}:{prev_page}", style="primary"),
            rp.btn("Next", f"adm:page:{token}:{next_page}", style="primary"),
        )
    )
    rows.append(
        rp.row(
            rp.btn("Confirm", f"adm:confirm:{token}", style="success"),
            rp.btn("Cancel", f"adm:cancel:{token}", style="danger"),
        )
    )

    return rp.RichPanel(
        blocks=[
            rp.quote(f"Select Admin Rights for {target_name}\nPage {page_idx + 1}/{total_pages}"),
            *rows,
        ]
    )


def _promoted_panel(token: str, info: dict) -> rp.RichPanel:
    rights: dict[str, bool] = info["rights"]
    granted = [label for page in RIGHT_PAGES for k, label in page if rights.get(k)]
    granted_txt = ", ".join(granted) if granted else "Basic Admin"
    title = info.get("title") or ""
    title_line = f"\n• Title: <code>{esc(title)}</code>" if title else ""
    body = (
        f"• Admin: {mention(info['target_id'], info['target_name'])} (<code>{info['target_id']}</code>)\n"
        f"• Promoted by: {mention(info['by_id'], info['by_name'])}{title_line}\n"
        f"• Rights ({len(granted)}/{len(ALL_RIGHT_KEYS)}): {esc(granted_txt)}"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Admin Promoted", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="👑"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn("Edit Rights", f"adm:edit:{token}", style="primary", icon=config.MAIN_COMMANDS_EMOJI_ID),
                rp.btn("Demote", f"adm:demote:{token}", style="danger"),
            ),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


def _demoted_panel(token: str, info: dict, by_id: int, by_name: str) -> rp.RichPanel:
    return rp.RichPanel(
        blocks=[
            rp.quote("Admin Demoted", emoji_id=config.NAV_CLOSE_EMOJI_ID, fallback="⬇️"),
            rp.para(
                f"• User: {mention(info['target_id'], info['target_name'])} (<code>{info['target_id']}</code>)\n"
                f"• Demoted by: {mention(by_id, by_name)}\n"
                f"• All administrator privileges have been removed."
            ),
            rp.divider(),
            rp.row(
                rp.btn("Re-Promote", f"adm:repromote:{token}", style="success", icon=config.MAIN_OWNER_EMOJI_ID),
                rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
        ]
    )


# ───────────────────────── COMMANDS ─────────────────────────
async def promote_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if not await _can_promote_caller(ctx, chat.id, user.id):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, you don't have the <b>Add New Admins</b> power.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    bot_member = await _get_bot_rights(ctx, chat.id)
    if not bot_member or (
        bot_member.status != ChatMemberStatus.OWNER
        and not bool(getattr(bot_member, "can_promote_members", False))
    ):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, I don't have the <b>Add New Admins</b> power. Please give it to me and try again.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    target, extra = await resolve_target(update, ctx)
    if not target:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to a user, or use <code>/promote @username | user_id [title]</code>.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    me = ctx.application.bot_data.get("me")
    if me and target.id == me.id:
        await say(ctx, chat.id, T("<blockquote>ℹ️ I cannot promote myself.</blockquote>"), reply_to=msg.message_id)
        return

    initial_rights = dict(DEFAULT_SELECTED_RIGHTS)
    try:
        tm = await ctx.bot.get_chat_member(chat.id, target.id)
        if tm.status == ChatMemberStatus.OWNER:
            await say(ctx, chat.id, T("<blockquote>👑 That user is already the group owner.</blockquote>"), reply_to=msg.message_id)
            return
        if tm.status == ChatMemberStatus.ADMINISTRATOR:
            initial_rights = _rights_from_member(tm)
    except TelegramError:
        pass

    custom_title = " ".join(extra).strip()[:16]
    info = {
        "chat_id": chat.id,
        "target_id": target.id,
        "target_name": target.first_name,
        "by_id": user.id,
        "by_name": user.first_name,
        "title": custom_title,
        "page": 0,
        "rights": _cap_rights_to_bot(initial_rights, bot_member),
    }
    tok = _new_token(info)
    await rp.send_panel(ctx, chat.id, _select_rights_panel(tok, info), reply_to=msg.message_id)


async def fullpromote_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if not await _can_promote_caller(ctx, chat.id, user.id):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, you don't have the <b>Add New Admins</b> power.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    bot_member = await _get_bot_rights(ctx, chat.id)
    if not bot_member or (
        bot_member.status != ChatMemberStatus.OWNER
        and not bool(getattr(bot_member, "can_promote_members", False))
    ):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, I don't have the <b>Add New Admins</b> power. Please give it to me and try again.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    target, extra = await resolve_target(update, ctx)
    if not target:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to a user, or use <code>/fullpromote @username | user_id [title]</code>.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    me = ctx.application.bot_data.get("me")
    if me and target.id == me.id:
        await say(ctx, chat.id, T("<blockquote>ℹ️ I cannot promote myself.</blockquote>"), reply_to=msg.message_id)
        return

    try:
        tm = await ctx.bot.get_chat_member(chat.id, target.id)
        if tm.status == ChatMemberStatus.OWNER:
            await say(ctx, chat.id, T("<blockquote>👑 That user is already the group owner.</blockquote>"), reply_to=msg.message_id)
            return
    except TelegramError:
        pass

    rights = _cap_rights_to_bot(FULL_PROMOTE_RIGHTS, bot_member)
    payload = _filter_promote_kwargs({"can_manage_chat": True, **rights})
    try:
        await ctx.bot.promote_chat_member(chat.id, target.id, **payload)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Promotion failed: <code>{esc(e)}</code></blockquote>"), reply_to=msg.message_id)
        return

    custom_title = " ".join(extra).strip()[:16]
    if custom_title:
        try:
            await ctx.bot.set_chat_administrator_custom_title(chat.id, target.id, custom_title)
        except TelegramError:
            pass

    _invalidate_admin_caches(chat.id)
    info = {
        "chat_id": chat.id,
        "target_id": target.id,
        "target_name": target.first_name,
        "by_id": user.id,
        "by_name": user.first_name,
        "title": custom_title,
        "page": 0,
        "rights": rights,
    }
    tok = _new_token(info)
    await rp.send_panel(ctx, chat.id, _promoted_panel(tok, info), reply_to=msg.message_id)


async def demote_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if not await _can_promote_caller(ctx, chat.id, user.id):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, you don't have the <b>Add New Admins</b> power.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    bot_member = await _get_bot_rights(ctx, chat.id)
    if not bot_member or (
        bot_member.status != ChatMemberStatus.OWNER
        and not bool(getattr(bot_member, "can_promote_members", False))
    ):
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>{mention(user)}, I don't have the <b>Add New Admins</b> power. Please give it to me and try again.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to an admin or provide their ID/@username.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    me = ctx.application.bot_data.get("me")
    if me and target.id == me.id:
        await say(ctx, chat.id, T("<blockquote>ℹ️ I cannot demote myself.</blockquote>"), reply_to=msg.message_id)
        return

    tm = None
    try:
        tm = await ctx.bot.get_chat_member(chat.id, target.id)
        if tm.status == ChatMemberStatus.OWNER:
            await say(ctx, chat.id, f"<blockquote>👑 {replies.pick('user_owner')}</blockquote>", reply_to=msg.message_id)
            return
        if tm.status != ChatMemberStatus.ADMINISTRATOR:
            await say(ctx, chat.id, f"<blockquote>ℹ️ {replies.pick('demote_already_not_admin')}</blockquote>", reply_to=msg.message_id)
            return
    except TelegramError:
        pass

    is_target_bot = bool(tm and getattr(tm.user, "is_bot", False))
    try:
        await ctx.bot.promote_chat_member(chat.id, target.id, **_filter_promote_kwargs(DEMOTE_RIGHTS))
    except TelegramError as e:
        if is_target_bot:
            # Bot-demote bypass: restrict -> immediately restore all_permissions
            try:
                await ctx.bot.restrict_chat_member(
                    chat.id,
                    target.id,
                    permissions=ChatPermissions(can_send_messages=False),
                )
                await ctx.bot.restrict_chat_member(
                    chat.id,
                    target.id,
                    permissions=ChatPermissions.all_permissions(),
                )
            except TelegramError as e2:
                await say(
                    ctx,
                    chat.id,
                    T(f"<blockquote>❌ Bot demotion failed: <code>{esc(e2)}</code></blockquote>"),
                    reply_to=msg.message_id,
                )
                return
        else:
            await say(
                ctx,
                chat.id,
                T(f"<blockquote>❌ Demotion failed: <code>{esc(e)}</code>\n<i>(Telegram only lets a bot demote admins it promoted.)</i></blockquote>"),
                reply_to=msg.message_id,
            )
            return

    _invalidate_admin_caches(chat.id)
    info = {
        "chat_id": chat.id,
        "target_id": target.id,
        "target_name": target.first_name,
        "by_id": user.id,
        "by_name": user.first_name,
        "title": "",
        "page": 0,
        "rights": _cap_rights_to_bot(DEFAULT_SELECTED_RIGHTS, bot_member),
    }
    tok = _new_token(info)
    await rp.send_panel(
        ctx,
        chat.id,
        _demoted_panel(tok, info, user.id, user.first_name),
        reply_to=msg.message_id,
    )


async def title_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _can_promote_caller(ctx, chat.id, user.id):
        await say(ctx, chat.id, T(f"<blockquote>{mention(user)}, you need the <b>Add New Admins</b> power to set titles.</blockquote>"), reply_to=msg.message_id)
        return
    target, extra = await resolve_target(update, ctx)
    new_title = " ".join(extra).strip()[:16]
    if not target or not new_title:
        await say(ctx, chat.id, T("<blockquote>Usage: reply to an admin with <code>.title Moderator</code> (max 16 chars).</blockquote>"), reply_to=msg.message_id)
        return
    try:
        await ctx.bot.set_chat_administrator_custom_title(chat.id, target.id, new_title)
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>✅ Set custom title for {mention(target.id, target.first_name)} to <code>{esc(new_title)}</code>.</blockquote>"),
            reply_to=msg.message_id,
        )
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Could not set title: <code>{esc(e)}</code></blockquote>"), reply_to=msg.message_id)


async def admins_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    try:
        admins = await ctx.bot.get_chat_administrators(chat.id)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Could not fetch admins: <code>{esc(e)}</code></blockquote>"), reply_to=msg.message_id)
        return

    owners = [a for a in admins if a.status == ChatMemberStatus.OWNER]
    others = [a for a in admins if a.status == ChatMemberStatus.ADMINISTRATOR and not a.user.is_bot]
    bots = [a for a in admins if a.status == ChatMemberStatus.ADMINISTRATOR and a.user.is_bot]

    lines: list[str] = []
    if owners:
        lines.append("<b>👑 Owner</b>")
        for o in owners:
            t = f" — <i>{esc(o.custom_title)}</i>" if getattr(o, "custom_title", None) else ""
            lines.append(f"• {mention(o.user)}{t}")
    if others:
        lines.append("\n<b>🛡 Administrators</b>")
        for a in others:
            t = f" — <i>{esc(a.custom_title)}</i>" if getattr(a, "custom_title", None) else ""
            anon = " 🕵️" if getattr(a, "is_anonymous", False) else ""
            lines.append(f"• {mention(a.user)}{anon}{t}")
    if bots:
        lines.append(f"\n<b>🤖 Admin Bots ({len(bots)})</b>")
        for b in bots[:10]:
            lines.append(f"• {mention(b.user)}")

    panel = rp.RichPanel(
        blocks=[
            rp.quote(f"Staff — {esc(chat.title or str(chat.id))}", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="👑"),
            rp.para("\n".join(lines) or "No administrators found."),
            rp.divider(),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


# ───────────────────────── INTERACTIVE CALLBACKS ─────────────────────────
async def admin_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) < 3:
        await qy.answer()
        return

    action = parts[1]
    token = parts[2]
    info = _sessions.get(token)
    if not info:
        await qy.answer("This panel has expired.", show_alert=True)
        return

    chat_id = info["chat_id"]
    if not await _can_promote_caller(ctx, chat_id, qy.from_user.id):
        await qy.answer("You need Add New Admins permission.", show_alert=True)
        return

    if action == "cancel":
        _sessions.pop(token, None)
        await qy.answer("Cancelled.")
        try:
            await qy.message.delete()
        except TelegramError:
            await rp.edit_panel(qy, rp.quick_panel("Promotion Cancelled", "No changes were applied.", fallback_emoji="❌"))
        return

    if action == "page" and len(parts) == 4:
        info["page"] = int(parts[3]) % len(RIGHT_PAGES)
        await rp.edit_panel(qy, _select_rights_panel(token, info))
        await qy.answer()
        return

    if action == "tog" and len(parts) == 4:
        field_name = parts[3]
        if field_name not in ALL_RIGHT_KEYS:
            await qy.answer()
            return
        bot_member = await _get_bot_rights(ctx, chat_id)
        desired = not bool(info["rights"].get(field_name))
        if desired and field_name != "is_anonymous" and bot_member and bot_member.status != ChatMemberStatus.OWNER:
            if not bool(getattr(bot_member, field_name, False)):
                await qy.answer("Bot doesn't have this right to grant.", show_alert=True)
                return
        info["rights"][field_name] = desired
        await rp.edit_panel(qy, _select_rights_panel(token, info))
        await qy.answer()
        return

    if action == "confirm":
        bot_member = await _get_bot_rights(ctx, chat_id)
        capped = _cap_rights_to_bot(info["rights"], bot_member)
        payload = _filter_promote_kwargs({"can_manage_chat": True, **capped})
        try:
            await ctx.bot.promote_chat_member(chat_id, info["target_id"], **payload)
        except TelegramError as e:
            await qy.answer(f"Promotion failed: {e}", show_alert=True)
            return
        if info.get("title"):
            try:
                await ctx.bot.set_chat_administrator_custom_title(chat_id, info["target_id"], info["title"])
            except TelegramError:
                pass
        _invalidate_admin_caches(chat_id)
        info["rights"] = capped
        info["by_id"] = qy.from_user.id
        info["by_name"] = qy.from_user.first_name
        await rp.edit_panel(qy, _promoted_panel(token, info))
        await qy.answer("Admin promoted 👑")
        return

    if action == "edit":
        info["page"] = 0
        await rp.edit_panel(qy, _select_rights_panel(token, info))
        await qy.answer()
        return

    if action == "demote":
        try:
            await ctx.bot.promote_chat_member(chat_id, info["target_id"], **_filter_promote_kwargs(DEMOTE_RIGHTS))
        except TelegramError as e:
            await qy.answer(f"Demote failed: {e}", show_alert=True)
            return
        _invalidate_admin_caches(chat_id)
        await rp.edit_panel(qy, _demoted_panel(token, info, qy.from_user.id, qy.from_user.first_name))
        await qy.answer("Demoted ⬇️")
        return

    if action == "repromote":
        info["page"] = 0
        await rp.edit_panel(qy, _select_rights_panel(token, info))
        await qy.answer("Select rights to re-promote")
        return

    await qy.answer()


def register(app):
    dual_command(app, "promote", promote_cmd, group_only=True, anon_right="promote_members")
    dual_command(app, "fullpromote", fullpromote_cmd, group_only=True, anon_right="promote_members")
    dual_command(app, "demote", demote_cmd, group_only=True, anon_right="promote_members")
    dual_command(app, ["title", "settitle"], title_cmd, group_only=True, anon_right="promote_members")
    dual_command(app, ["admins", "adminlist"], admins_cmd, group_only=True)
    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^adm:"))
