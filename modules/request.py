"""Join-request plugin: /request enable|on , /request disable|off (or .request).

When enabled in a group, every new join request is announced in the chat as a
Bot API 10.3 Rich Table Card:
    [emoji] Jσɪη Rєqυєѕт
    | Nαмє     | requester         |
    | Uѕєяηαмє | @username         |
    | Sтαтυѕ   | Pєηᴅɪηɢ           |
    [ Aᴄᴄєᴘᴛ ]  [ Dєᴄʟɪηє ]
After Accept / Decline the card updates to "Aᴘᴘʀσᴠєᴅ Bʏ <admin>" / "Dєᴄʟɪηєᴅ Bʏ <admin>"
and buttons are removed. Only admins with 'Invite Users' power (or owner) can act.
Also includes optional DM human-verification notice for incoming join requests.
"""
from __future__ import annotations

import logging
import os
import sys
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    CallbackQueryHandler,
    ChatJoinRequestHandler,
    CommandHandler,
    ContextTypes,
)

import config
import database as dbase
import rich_panel as rp
from common import (
    dual_command,
    esc,
    get_member,
    member_has,
    private_effect_kwargs,
)

log = logging.getLogger("request")

HELP_TXT = (
    "<b>✦ join request</b>\n\n"
    "• <code>/request enable</code> (or <code>.request on</code>) — announce new join requests "
    "in the group as a Rich Table card with Accept / Decline buttons\n"
    "• <code>/request disable</code> (or <code>.request off</code>) — stop the notifications\n"
    "• <code>/request</code> — show current status\n\n"
    "<b>requirements:</b>\n"
    "➤ admin with 'Invite Users' permission\n"
    "➤ bot must be admin with 'Invite Users' too\n"
    "➤ group must have 'approve new members' (join requests) turned on"
)

COMMANDS = [("request", "Join request notifications on/off")]

ON_WORDS = {"enable", "on", "yes", "true"}
OFF_WORDS = {"disable", "off", "no", "false"}

# ───────────────────── DATABASE CACHE (backed by database.py) ─────────────────────
_cache: dict[int, bool] = {}  # chat_id -> bool


async def _is_enabled(chat_id: int) -> bool:
    if chat_id in _cache:
        return _cache[chat_id]
    try:
        val = await dbase.join_request_get(chat_id)
    except Exception as e:
        log.warning("[request] db read failed: %s", e)
        return False
    _cache[chat_id] = val
    return val


async def _set_enabled(chat_id: int, value: bool) -> None:
    _cache[chat_id] = bool(value)
    try:
        await dbase.join_request_set(chat_id, bool(value))
    except Exception as e:
        log.warning("[request] db write failed: %s", e)


# ───────────────────── HELPERS ─────────────────────
async def _can_invite(ctx, chat_id: int, user_id: int) -> bool:
    """Owner, or admin with 'Invite Users' power."""
    if user_id in config.OWNERS or user_id == config.BOT_OWNER_ID:
        return True
    m = await get_member(ctx, chat_id, user_id)
    return member_has(m, "invite_users")


# ───────────────────── RICH CARD (Bot API 10.3 "table" block) ─────────────────────
JOIN_EMOJI_ID = "5992513524440502236"       # custom (premium) emoji before the title
JOIN_EMOJI_FALLBACK = "🌷"
EDIT_KEEPS_EMOJI = False                    # Telegram bug #904: edits drop premium emoji in groups
ACCEPTED_EMOJI_ID = "6264701961518457695"   # title emoji after the request is accepted
ACCEPTED_EMOJI_FALLBACK = "✅"
TITLE = "Jσɪη Rєqυєѕт"

L_NAME = "Nαмє"
L_USERNAME = "Uѕєяηαмє"
L_STATUS = "Sтαтυѕ"
L_APPROVED = "Aᴘᴘʀσᴠєᴅ Bʏ"
L_DECLINED = "Dєᴄʟɪηєᴅ Bʏ"
L_PENDING = "Pєηᴅɪηɢ"

BTN_ACCEPT = "Aᴄᴄєᴘᴛ"
BTN_DECLINE = "Dєᴄʟɪηє"

_pending: dict[tuple[int, int], dict] = {}


def _mention(name: str, uid: int, is_bot: bool = False) -> dict:
    """Clickable (blue) mention that works for users without username too."""
    return {
        "type": "text_mention",
        "text": name,
        "user": {"id": uid, "is_bot": is_bot, "first_name": name},
    }


def _cell(text, header: bool = False) -> dict:
    return {"text": text, "align": "center" if header else "left", "valign": "middle"}


def _hl_cell(text) -> dict:
    """Label cell shaded like a header cell (<th>): full-cell background, centered."""
    return {"text": text, "is_header": True, "align": "center", "valign": "middle"}


def _title_text(
    use_emoji: bool = True,
    emoji_id: str = JOIN_EMOJI_ID,
    fallback: str = JOIN_EMOJI_FALLBACK,
):
    if use_emoji:
        return [
            {
                "type": "custom_emoji",
                "custom_emoji_id": emoji_id,
                "alternative_text": fallback,
            },
            " ",
            TITLE,
        ]
    return f"{fallback} {TITLE}"


def _card(
    name: str,
    uid: int,
    username: str | None,
    status_text,
    buttons: list | None = None,
    use_emoji: bool = True,
    emoji_id: str = JOIN_EMOJI_ID,
    fallback: str = JOIN_EMOJI_FALLBACK,
) -> dict:
    """Title + 3-row table (Name / Username / Status)."""
    uname = f"@{username}" if username else "—"
    blocks = [
        {"type": "paragraph", "text": _title_text(use_emoji, emoji_id, fallback)},
        {
            "type": "table",
            "is_bordered": True,
            "cells": [
                [_hl_cell(L_NAME), _cell(_mention(name, uid))],
                [_hl_cell(L_USERNAME), _cell(uname)],
                [_hl_cell(L_STATUS), _cell(status_text)],
            ],
        },
    ]
    if buttons:
        blocks.append({"type": "buttons", "buttons": buttons})
    return {"blocks": blocks}


def _request_panel(user, use_emoji: bool = True) -> dict:
    """Pending card: Status = Pending (Accept / Decline are inline buttons)."""
    return _card(user.full_name, user.id, user.username, L_PENDING, None, use_emoji)


def _request_keyboard(uid: int) -> InlineKeyboardMarkup:
    """Inline Accept / Decline buttons attached to the join request card."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            BTN_ACCEPT,
            callback_data=f"rq:a:{uid}",
            api_kwargs={"style": "success"},
        ),
        InlineKeyboardButton(
            BTN_DECLINE,
            callback_data=f"rq:d:{uid}",
            api_kwargs={"style": "danger"},
        ),
    ]])


def _result_panel(
    name: str,
    uid: int,
    username: str | None,
    accepted: bool,
    admin,
    use_emoji: bool = True,
) -> dict:
    """Final card after approval/decline: buttons removed, status shows acting admin."""
    label = L_APPROVED if accepted else L_DECLINED
    who = _mention(admin.full_name, admin.id)
    if accepted:
        return _card(
            name, uid, username, [f"{label}\n", who], None, use_emoji,
            ACCEPTED_EMOJI_ID, ACCEPTED_EMOJI_FALLBACK,
        )
    return _card(name, uid, username, [f"{label}\n", who], None, use_emoji)


def _fallback_html(name: str, uid: int, username: str | None, status_line: str) -> str:
    """Plain-HTML fallback if rich messages fail completely."""
    uname = f"@{esc(username)}" if username else "—"
    return (
        f'<tg-emoji emoji-id="{JOIN_EMOJI_ID}">{JOIN_EMOJI_FALLBACK}</tg-emoji> {TITLE}\n'
        f'<blockquote>{L_NAME}: <a href="tg://user?id={uid}">{esc(name)}</a>\n'
        f"{L_USERNAME}: {uname}\n"
        f"{L_STATUS}: {status_line}</blockquote>"
    )


async def _send_card_with_keyboard(bot, chat_id: int, card: dict, kb: InlineKeyboardMarkup | None):
    return await bot.do_api_request(
        "sendRichMessage",
        api_kwargs={
            "chat_id": chat_id,
            "rich_message": card,
            **({"reply_markup": kb.to_dict()} if kb else {}),
        },
    )


async def _edit_card(bot, chat_id: int, message_id: int, card: dict):
    return await bot.do_api_request(
        "editMessageText",
        api_kwargs={"chat_id": chat_id, "message_id": message_id, "rich_message": card},
    )


# ───────────────────── JOIN REQUEST EVENT ─────────────────────
async def on_join_request(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    req = update.chat_join_request
    if not req:
        return
    chat, user = req.chat, req.from_user
    enabled = await _is_enabled(chat.id)
    log.info("[request] join request: chat=%s user=%s enabled=%s", chat.id, user.id, enabled)
    if user.is_bot or not enabled:
        return
    if len(_pending) > 5000:
        _pending.clear()
    _pending[(chat.id, user.id)] = {"name": user.full_name, "username": user.username}

    sent = False
    for use_emoji in (True, False):
        try:
            await _send_card_with_keyboard(
                ctx.bot, chat.id, _request_panel(user, use_emoji), _request_keyboard(user.id)
            )
            sent = True
            break
        except Exception as e:
            log.warning("[request] rich send failed (emoji=%s): %s", use_emoji, e)
    if not sent:
        kb = _request_keyboard(user.id)
        txt = _fallback_html(user.full_name, user.id, user.username, L_PENDING)
        try:
            await ctx.bot.send_message(chat.id, txt, parse_mode=ParseMode.HTML, reply_markup=kb)
        except TelegramError as e2:
            log.error("[request] fallback send failed: %s", e2)


# ───────────────────── ACCEPT / DECLINE BUTTONS ─────────────────────
async def request_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    try:
        _, action, uid = qy.data.split(":")
        target_id = int(uid)
    except ValueError:
        await qy.answer()
        return

    msg = qy.message
    chat_id = msg.chat.id
    admin = qy.from_user

    if not await _can_invite(ctx, chat_id, admin.id):
        await qy.answer("Only admins with 'Invite Users' power can use these buttons.", show_alert=True)
        return

    accept = action == "a"
    try:
        if accept:
            await ctx.bot.approve_chat_join_request(chat_id, target_id)
        else:
            await ctx.bot.decline_chat_join_request(chat_id, target_id)
    except BadRequest as e:
        err = str(e).lower()
        if "already" in err or "hide_requester_missing" in err or "not found" in err:
            await qy.answer("This request was already handled or cancelled by the user.", show_alert=True)
            try:
                await ctx.bot.delete_message(chat_id, msg.message_id)
            except TelegramError:
                pass
        else:
            await qy.answer("I need the 'Invite Users' admin power to do this.", show_alert=True)
        return
    except TelegramError:
        await qy.answer("Something went wrong, try again.", show_alert=True)
        return

    await qy.answer("Accepted ✅" if accept else "Declined ❌")

    info = _pending.pop((chat_id, target_id), None) or {}
    name = info.get("name")
    username = info.get("username")
    if not name:
        name = str(target_id)
        try:
            cm = await ctx.bot.get_chat_member(chat_id, target_id)
            name = cm.user.full_name
            username = cm.user.username
        except TelegramError:
            pass

    edited = False
    if not EDIT_KEEPS_EMOJI:
        try:
            await _send_card_with_keyboard(
                ctx.bot,
                chat_id,
                _result_panel(name, target_id, username, accept, admin, True),
                None,
            )
            edited = True
            try:
                await ctx.bot.delete_message(chat_id, msg.message_id)
            except TelegramError as e:
                log.warning("[request] could not delete old card: %s", e)
        except Exception as e:
            log.warning("[request] resend failed, falling back to edit: %r", e)

    if not edited:
        for use_emoji in (True, False):
            try:
                await _edit_card(
                    ctx.bot,
                    chat_id,
                    msg.message_id,
                    _result_panel(name, target_id, username, accept, admin, use_emoji),
                )
                edited = True
                break
            except Exception as e:
                log.warning("[request] rich edit failed (emoji=%s): %r", use_emoji, e)

    if edited:
        try:
            await qy.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass

    if not edited:
        label = L_APPROVED if accept else L_DECLINED
        try:
            await qy.edit_message_text(
                _fallback_html(
                    name,
                    target_id,
                    username,
                    f'{label} <a href="tg://user?id={admin.id}">{esc(admin.full_name)}</a>',
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass


# ───────────────────── /request COMMAND ─────────────────────
async def request_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat:
        return

    async def reply(header: str, body: str = "", emoji: str = "✨"):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(header, body, fallback_emoji=emoji),
            reply_to=msg.message_id,
        )

    if chat.type == ChatType.PRIVATE:
        await reply("Join Request", "The <code>/request</code> command works inside groups only.", emoji="🔐")
        return

    if not user:
        return
    if not await _can_invite(ctx, chat.id, user.id):
        await reply("Permission Required", "You need admin with <b>Invite Users</b> power to use this.", emoji="🔐")
        return

    parts = (msg.text or "").split()
    arg = parts[1].lower() if len(parts) > 1 else ""

    if arg in ON_WORDS:
        bm = None
        try:
            bm = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
        except TelegramError:
            pass
        if not bm or bm.status != ChatMemberStatus.ADMINISTRATOR or not getattr(bm, "can_invite_users", False):
            await reply("Bot Permission Required", "I must be admin with <b>Invite Users</b> power first, then enable again.", emoji="🔧")
            return
        await _set_enabled(chat.id, True)
        await reply("Join Request Enabled", "✨ New join requests will now appear as Rich Table cards.", emoji="🎉")
    elif arg in OFF_WORDS:
        await _set_enabled(chat.id, False)
        await reply("Join Request Disabled", "🔥 Join request notifications are now turned off.", emoji="🔥")
    else:
        state = "Enabled ✅" if await _is_enabled(chat.id) else "Disabled ❌"
        await reply(
            f"Join Request: {state}",
            "Use <code>/request enable</code> (or <code>on</code>)\n"
            "Use <code>/request disable</code> (or <code>off</code>)",
            emoji="✨",
        )


# ───────────────────── DM VERIFICATION (join request -> bot DM) ─────────────────────
DM_VERIFY_ENABLED = os.getenv("JOIN_DM_VERIFY", "1") != "0"
DM_COOLDOWN = 600

VERIFY_TXT = (
    "<blockquote><b>✨ 𝙫𝙚𝙧𝙞𝙛𝙞𝙘𝙖𝙩𝙞𝙤𝙣</b>\n\n"
    "𝙝𝙚𝙮 <b>{name}</b> !\n"
    "𝙮𝙤𝙪 𝙝𝙖𝙫𝙚 𝙨𝙚𝙣𝙩 𝙖 𝙟𝙤𝙞𝙣 𝙧𝙚𝙦𝙪𝙚𝙨𝙩 𝙩𝙤 <b>{group}</b>.\n"
    "𝙥𝙡𝙚𝙖𝙨𝙚 𝙫𝙚𝙧𝙞𝙛𝙮 𝙩𝙝𝙖𝙩 𝙮𝙤𝙪 𝙖𝙧𝙚 𝙣𝙤𝙩 𝙖 𝙧𝙤𝙗𝙤𝙩 𝙗𝙮 𝙩𝙖𝙥𝙥𝙞𝙣𝙜 𝙩𝙝𝙚 𝙗𝙪𝙩𝙩𝙤𝙣 𝙗𝙚𝙡𝙤𝙬.</blockquote>"
)
BTN_VERIFY = "Vєʀɪғʏ"
VERIFY_PAYLOAD = "verify"

_notice_msg: dict[int, int] = {}
_dm_sent: dict[tuple[int, int], float] = {}
_verified_ids: set[int] = set()
_start_handler = None


def set_start_handler(fn) -> None:
    """Wire bot's /start handler (e.g., request.set_start_handler(panels.start_cmd))."""
    global _start_handler
    _start_handler = fn


def _get_start_handler():
    if _start_handler:
        return _start_handler
    for name in ("modules.panels", "__main__", "bot"):
        fn = getattr(sys.modules.get(name), "start_cmd", None)
        if fn:
            return fn
    return None


async def _is_verified(user_id: int) -> bool:
    if user_id in _verified_ids:
        return True
    try:
        if await dbase.join_verified_check(user_id):
            _verified_ids.add(user_id)
            return True
    except Exception as e:
        log.warning("[request] verified read failed: %s", e)
    return False


async def _mark_verified(user_id: int) -> None:
    _verified_ids.add(user_id)
    try:
        await dbase.join_verified_mark(user_id)
    except Exception as e:
        log.warning("[request] verified write failed: %s", e)


def _verify_keyboard(username: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            BTN_VERIFY,
            url=f"https://t.me/{username}?start={VERIFY_PAYLOAD}",
            api_kwargs={"style": "success"},
        ),
    ]])


async def on_join_request_dm(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Send a DM human-verification notice when a user requests to join a managed group."""
    req = update.chat_join_request
    if not req or not DM_VERIFY_ENABLED:
        return
    chat, user = req.chat, req.from_user
    if user.is_bot:
        return
    now = time.time()
    key = (chat.id, user.id)
    if now - _dm_sent.get(key, 0) < DM_COOLDOWN:
        return
    if await _is_verified(user.id):
        return
    if len(_dm_sent) > 5000:
        _dm_sent.clear()
    _dm_sent[key] = now

    me = ctx.application.bot_data.get("me")
    username = me.username if me else ctx.bot.username
    panel = rp.RichPanel(
        blocks=[
            rp.quote(
                f"Verification\n\nHey {esc(user.full_name)}!\n"
                f"You have sent a join request to {esc(chat.title or 'the group')}.\n"
                f"Please verify that you are not a robot by tapping the button below.",
                emoji_id=config.PREMIUM_EMOJIS["✨"],
                fallback="✨",
            ),
            rp.row(
                rp.btn(
                    BTN_VERIFY,
                    url=f"https://t.me/{username}?start={VERIFY_PAYLOAD}",
                    style="success",
                    fancy=False,
                )
            ),
        ]
    )
    try:
        sent = await rp.send_panel(ctx, req.user_chat_id, panel)
        mid = getattr(sent, "message_id", None) if not isinstance(sent, dict) else sent.get("message_id")
        if mid:
            if len(_notice_msg) > 5000:
                _notice_msg.clear()
            _notice_msg[user.id] = mid
    except TelegramError as e:
        log.warning("[request] verify DM failed for %s: %s", user.id, e)


async def verify_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy:
        return
    await qy.answer()
    try:
        await qy.message.delete()
    except TelegramError:
        pass
    await _mark_verified(qy.from_user.id)
    fn = _get_start_handler()
    if fn:
        try:
            await fn(update, ctx)
        except Exception as e:
            log.warning("[request] start flow failed: %r", e)


async def verify_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """On '/start verify', delete the DM verification notice and mark user verified before start_cmd runs."""
    chat, user = update.effective_chat, update.effective_user
    if not user or not chat or chat.type != ChatType.PRIVATE:
        return
    if not ctx.args or ctx.args[0].lower() != VERIFY_PAYLOAD:
        return
    await _mark_verified(user.id)
    mid = _notice_msg.pop(user.id, None)
    if mid:
        try:
            await ctx.bot.delete_message(chat.id, mid)
        except TelegramError:
            pass


def register(app):
    dual_command(app, "request", request_cmd, anon_right="invite_users")
    app.add_handler(ChatJoinRequestHandler(on_join_request), group=config.REQUEST_JOIN_GROUP)
    app.add_handler(CallbackQueryHandler(request_cb, pattern=r"^rq:"))
    app.add_handler(ChatJoinRequestHandler(on_join_request_dm), group=config.REQUEST_DM_GROUP)
    app.add_handler(CallbackQueryHandler(verify_cb, pattern=r"^rqv:"))
    app.add_handler(CommandHandler("start", verify_start), group=config.REQUEST_VERIFY_START_GROUP)
