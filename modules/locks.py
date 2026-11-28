"""Locks plugin: 34 granular lock types + user approval system + Rich Panel /locktypes (MongoDB)."""
from __future__ import annotations

import html
import logging
import re
import time
import unicodedata

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from cache import TTLCache
from common import (
    F,
    T,
    dual_command,
    is_anon_admin,
    is_bot_owner,
    resolve_target,
    say,
)
from richtext import has_rich, rich_info, rich_text

log = logging.getLogger("locks")

BOT_OWNER_ID = config.OWNER_ID

HELP_TXT = (
    "<b>🔒 Group Locks (34 Types) &amp; Approvals</b>\n\n"
    "Auto-delete specific content types from non-admin, non-approved members.\n\n"
    "<b>Commands:</b>\n"
    "• <code>.lock &lt;type(s)&gt;</code> — lock one or more types (e.g. <code>.lock url rtl photo</code>)\n"
    "• <code>.unlock &lt;type(s)&gt;</code> — unlock types (or <code>.unlock all</code>)\n"
    "• <code>.locks</code> — list currently active locks\n"
    "• <code>.locktypes</code> — interactive Rich Panel of all 34 lockable types\n"
    "• <code>.approve</code> / <code>.unapprove</code> — exempt a user from locks\n"
    "• <code>.unapproveall</code> / <code>.approved</code> — manage approved users"
)

COMMANDS = [
    ("lock", "Lock message types"),
    ("unlock", "Unlock message types"),
    ("locks", "List currently locked types"),
    ("locktypes", "Show all 34 lockable types"),
    ("approve", "Approve a user (locks won't apply)"),
    ("unapprove", "Unapprove a user"),
    ("unapproveall", "Remove every approved user (asks confirmation)"),
    ("approved", "List approved users"),
]

LOCKTYPES = [
    "all", "album", "anonchannel", "audio", "bot", "botlink", "button",
    "command", "contact", "document", "email", "emoji", "emojicustom",
    "forward", "forwardbot", "forwardchannel", "forwarduser", "game",
    "gif", "inline", "invitelink", "url", "location", "phone", "photo",
    "poll", "rich", "rtl", "spoiler", "sticker", "text", "video",
    "videonote", "voice",
]

LOCK_DESC = {
    "all": "Lock all message types.",
    "album": "Messages containing multiple photos/videos.",
    "anonchannel": "Messages sent anonymously by channels.",
    "audio": "Audio files.",
    "bot": "Stop users from adding bots to the chat.",
    "botlink": "Links to Telegram bots.",
    "button": "Messages with inline buttons.",
    "command": "Commands (messages starting with /).",
    "contact": "Shared contacts.",
    "document": "Documents/files.",
    "email": "Email addresses.",
    "emoji": "Emojis.",
    "emojicustom": "Premium custom emojis.",
    "forward": "Forwarded messages.",
    "forwardbot": "Messages forwarded from bots.",
    "forwardchannel": "Messages forwarded from channels or chats.",
    "forwarduser": "Messages forwarded from users.",
    "game": "Games.",
    "gif": "GIFs/Animations.",
    "inline": "Messages sent via inline bots.",
    "invitelink": "Messages containing private and public links (or usernames) to Telegram groups or channels.",
    "url": "URLs/Links (except group's own links).",
    "location": "Locations.",
    "phone": "Phone numbers.",
    "photo": "Photos.",
    "poll": "Polls.",
    "rich": "Rich messages (Bot API 10.1+ formatted messages with blocks, quotes, tables, buttons).",
    "rtl": "Right-to-left text (Arabic, Persian, Urdu, Hebrew...) and RTL override characters.",
    "spoiler": "Spoilers.",
    "sticker": "Stickers.",
    "text": "Plain text messages (no media).",
    "video": "Videos.",
    "videonote": "Video notes (round videos).",
    "voice": "Voice messages.",
}

UNAPPROVEALL_PENDING: dict[str, dict] = {}
UNAPPROVEALL_TTL = 300
EMOJI_CONFIRM = "5990055153879748658"
EMOJI_CANCEL = "5990160522312421883"

_ADMIN_CACHE = TTLCache(maxsize=25000, ttl=600.0)
_MENTION_CACHE = TTLCache(maxsize=15000, ttl=86400.0)
_LOCKS_CACHE = TTLCache(maxsize=10000, ttl=15.0)
_BOTPERM_CACHE = TTLCache(maxsize=10000, ttl=120.0)
_RTL_BIDI = {"R", "AL", "RLE", "RLO", "RLI"}

_EMOJI_RE = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\U0001F004\U0001F0CF\U0001F170-\U0001F251"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U00002B00-\U00002BFF"
    "\U0000231A-\U000023FF"
    "\U00002190-\U000021FF"
    "\U000025A0-\U000025FF"
    "\U00003030\U0000303D\U00003297\U00003299"
    "\U0000203C\U00002049\U00002122\U00002139"
    "]+",
    flags=re.UNICODE,
)
_TME_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(\+?[\w\-]+)", re.I)
_WHISPER_BTN = re.compile(r"^wh:[pa]:[0-9a-f]{12}$")


def _has_rtl(text: str) -> bool:
    if not text or text.isascii():
        return False
    return any(ord(ch) > 127 and unicodedata.bidirectional(ch) in _RTL_BIDI for ch in text)


def _classify_link(candidate: str, chat):
    m = _TME_RE.search(candidate or "")
    if not m:
        return "url"
    handle = m.group(1)
    low = handle.lower()
    if low in ("joinchat", "addlist", "c") or handle.startswith("+"):
        return "invitelink"
    own = (getattr(chat, "username", None) or "").lower()
    if own and low == own:
        return None
    if low.endswith("bot"):
        return "botlink"
    return "invitelink"


async def _is_admin(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    key = (chat_id, user_id)
    hit, val = _ADMIN_CACHE.get_with_hit(key)
    if hit:
        return bool(val)
    try:
        member = await ctx.bot.get_chat_member(chat_id, user_id)
        res = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except TelegramError:
        res = False
    _ADMIN_CACHE.set(key, res)
    return res


async def _locks_data(chat_id: int) -> dict:
    hit, val = _LOCKS_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    data = await dbase.locks_get(chat_id)
    _LOCKS_CACHE.set(chat_id, data)
    return data


def _invalidate(chat_id: int) -> None:
    _LOCKS_CACHE.pop(chat_id, None)


def build_locktypes_panel(show_back: bool = False) -> rp.RichPanel:
    """3-column Rich Panel displaying all 34 lock types (tap any to inspect description)."""
    blocks: list = [
        rp.quote("Available Lock Types (34)", emoji_id=config.MODULE_EMOJI["locks"], fallback="🔒"),
        rp.para("Tap any lock type below to see what it blocks:"),
        rp.divider(),
    ]
    btn_row: list[rp.PanelButton] = []
    for lt in LOCKTYPES:
        btn_row.append(rp.btn(lt, f"lockinfo:{lt}", style="primary"))
        if len(btn_row) == 3:
            blocks.append(rp.ButtonRow(buttons=btn_row))
            btn_row = []
    if btn_row:
        blocks.append(rp.ButtonRow(buttons=btn_row))

    if show_back:
        blocks.append(rp.divider())
        blocks.append(
            rp.row(
                rp.btn("Back", "ui:help_index", style="primary", icon=config.NAV_BACK_EMOJI_ID),
                rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            )
        )
    else:
        blocks.append(rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)))
    return rp.RichPanel(blocks=blocks)


def _has_media(msg) -> bool:
    return bool(
        msg.photo or msg.video or msg.audio or msg.voice
        or msg.document or msg.sticker or msg.animation or msg.video_note
    )


async def _is_full_admin_for_locks(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    try:
        m = await ctx.bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    if m.status == ChatMemberStatus.OWNER:
        return True
    return m.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(m, "can_change_info", False))


async def _apply_lock(chat_id: int, items: list[str]) -> None:
    data = await dbase.locks_get(chat_id)
    locks = set(data["locks"])
    unlocks = set(data["unlocks"])
    if "all" in items:
        locks = {"all"}
        unlocks = set()
    else:
        for item in items:
            locks.add(item)
            unlocks.discard(item)
    await dbase.locks_set_locks(chat_id, locks)
    await dbase.locks_set_unlocks(chat_id, unlocks)
    _invalidate(chat_id)


async def _apply_unlock(chat_id: int, items: list[str]) -> None:
    data = await dbase.locks_get(chat_id)
    locks = set(data["locks"])
    unlocks = set(data["unlocks"])
    if "all" in items:
        locks = set()
        unlocks = set()
    else:
        for item in items:
            locks.discard(item)
            unlocks.discard(item)
            if "all" in locks:
                unlocks.add(item)
    if "all" not in locks:
        unlocks = set()
    await dbase.locks_set_locks(chat_id, locks)
    await dbase.locks_set_unlocks(chat_id, unlocks)
    _invalidate(chat_id)


def _entity_text(msg, e, caption: bool) -> str:
    try:
        return msg.parse_caption_entity(e) if caption else msg.parse_entity(e)
    except Exception:
        return ""


def _get_msg_types(msg, chat=None) -> set[str]:
    types: set[str] = set()
    has_media = _has_media(msg)
    text = msg.text or ""
    caption = msg.caption or ""

    if msg.text and not has_media:
        types.add("text")
    if msg.photo:
        types.add("photo")
    if msg.video:
        types.add("video")
    if msg.audio:
        types.add("audio")
    if msg.voice:
        types.add("voice")
    if msg.video_note:
        types.add("videonote")
    if msg.poll:
        types.add("poll")
    if msg.contact:
        types.add("contact")
    if msg.location or getattr(msg, "venue", None):
        types.add("location")
    if getattr(msg, "game", None):
        types.add("game")
    if msg.media_group_id:
        types.add("album")
    if msg.reply_markup:
        types.add("button")
    if getattr(msg, "via_bot", None):
        types.add("inline")
    if msg.animation:
        types.add("gif")
    elif msg.document:
        types.add("document")
    if msg.sticker:
        types.add("sticker")

    sc = getattr(msg, "sender_chat", None)
    if sc and not getattr(sc, "is_forum", False) and not (chat and sc.id == chat.id):
        types.add("anonchannel")
    if msg.from_user and msg.from_user.is_bot and not sc:
        types.add("bot")

    origin = getattr(msg, "forward_origin", None)
    if origin is not None or getattr(msg, "forward_date", None):
        types.add("forward")
        otype = getattr(origin, "type", None)
        if otype in ("channel", "chat"):
            types.add("forwardchannel")
        elif otype == "user":
            su = getattr(origin, "sender_user", None)
            types.add("forwardbot" if (su and su.is_bot) else "forwarduser")
        elif otype == "hidden_user":
            types.add("forwarduser")

    rich_plain = ""
    if has_rich(msg):
        types.add("rich")
        rich_plain = rich_text(msg)
        r_urls, r_types, r_rtl = rich_info(msg)
        if r_rtl:
            types.add("rtl")
        for u in r_urls:
            kind = _classify_link(u, chat)
            if kind:
                types.add(kind)
        for t in r_types:
            if "custom_emoji" in t:
                types.update(("emoji", "emojicustom"))
            elif "email" in t:
                types.add("email")
            elif "phone" in t:
                types.add("phone")
            elif "spoiler" in t:
                types.add("spoiler")

    if _EMOJI_RE.search(text) or _EMOJI_RE.search(caption) or _EMOJI_RE.search(rich_plain):
        types.add("emoji")
    if _has_rtl(text) or _has_rtl(caption) or _has_rtl(rich_plain):
        types.add("rtl")

    for e in msg.entities or []:
        if e.type == "bot_command" and e.offset == 0:
            types.add("command")
            break

    for ents, is_caption in ((msg.entities or [], False), (msg.caption_entities or [], True)):
        for e in ents:
            if e.type in ("url", "text_link"):
                shown = _entity_text(msg, e, is_caption)
                cand = e.url if (e.type == "text_link" and getattr(e, "url", None)) else shown
                kind = _classify_link(cand, chat)
                if kind is None and e.type == "text_link":
                    kind = _classify_link(shown, chat)
                if kind:
                    types.add(kind)
            elif e.type == "email":
                types.add("email")
            elif e.type == "phone_number":
                types.add("phone")
            elif e.type == "spoiler":
                types.add("spoiler")
            elif e.type == "custom_emoji":
                types.update(("emoji", "emojicustom"))

    return types


def _has_content(msg) -> bool:
    return bool(
        msg.text or msg.caption or has_rich(msg) or _has_media(msg) or msg.poll
        or msg.contact or msg.location or getattr(msg, "venue", None)
        or getattr(msg, "dice", None) or getattr(msg, "game", None)
    )


async def _mention_kind(ctx: ContextTypes.DEFAULT_TYPE, username: str) -> str:
    key = username.lower()
    hit, val = _MENTION_CACHE.get_with_hit(key)
    if hit:
        return str(val)
    kind = "other"
    try:
        c = await ctx.bot.get_chat(f"@{username}")
        if c.type in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
            kind = "chat"
        elif key.endswith("bot"):
            kind = "bot"
    except TelegramError:
        kind = "other"
    _MENTION_CACHE.set(key, kind)
    return kind


async def _mention_types(ctx: ContextTypes.DEFAULT_TYPE, msg, chat) -> set[str]:
    out: set[str] = set()
    own = (getattr(chat, "username", None) or "").lower()
    n = 0
    for ents, is_caption in ((msg.entities or [], False), (msg.caption_entities or [], True)):
        for e in ents:
            if e.type != "mention":
                continue
            name = _entity_text(msg, e, is_caption).lstrip("@")
            if not name or name.lower() == own:
                continue
            n += 1
            if n > 3:
                return out
            kind = await _mention_kind(ctx, name)
            if kind == "chat":
                out.add("invitelink")
            elif kind == "bot":
                out.add("botlink")
    return out


def _is_own_whisper(ctx: ContextTypes.DEFAULT_TYPE, msg) -> bool:
    via = getattr(msg, "via_bot", None)
    if not via or via.id != ctx.bot.id:
        return False
    markup = getattr(msg, "reply_markup", None)
    try:
        for row in markup.inline_keyboard:
            for b in row:
                if _WHISPER_BTN.match(getattr(b, "callback_data", None) or ""):
                    return True
    except AttributeError:
        pass
    return False


async def is_message_locked(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, msg, chat=None) -> bool:
    data = await _locks_data(chat_id)
    active = data.get("locks", set())
    unlocked = data.get("unlocks", set())
    if not active:
        return False
    if _is_own_whisper(ctx, msg):
        return False

    msg_types = _get_msg_types(msg, chat)
    if ("invitelink" in active or "botlink" in active or "all" in active) and (msg.entities or msg.caption_entities):
        msg_types |= await _mention_types(ctx, msg, chat)

    if "all" in active:
        if not msg_types:
            return _has_content(msg)
        return any(t not in unlocked for t in msg_types)

    return any(t in active and t not in unlocked for t in msg_types)


def _parse_items(args) -> list[str]:
    out: list[str] = []
    for a in args or []:
        for part in a.replace(",", " ").split():
            part = part.lower()
            if part and part not in out:
                out.append(part)
    return out


# ───────────────────────── COMMANDS ─────────────────────────
async def lock_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _is_full_admin_for_locks(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with <b>Change Group Info</b> permission can use this.</blockquote>"), reply_to=msg.message_id)
        return
    if not ctx.args:
        await say(ctx, chat.id, T("<blockquote>Usage: <code>/lock item(s)</code> — example: <code>/lock rtl photo url</code></blockquote>"), reply_to=msg.message_id)
        return
    items = _parse_items(ctx.args)
    invalid = [html.escape(i) for i in items if i not in LOCKTYPES]
    if invalid:
        await say(ctx, chat.id, T(f"<blockquote>Invalid lock types: {', '.join(invalid)}</blockquote>"), reply_to=msg.message_id)
        return
    await _apply_lock(chat.id, items)
    await say(ctx, chat.id, T(f"<blockquote>✅ Locked: <code>{', '.join(items)}</code></blockquote>"), reply_to=msg.message_id)


async def unlock_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _is_full_admin_for_locks(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with <b>Change Group Info</b> permission can use this.</blockquote>"), reply_to=msg.message_id)
        return
    if not ctx.args:
        await say(ctx, chat.id, T("<blockquote>Usage: <code>/unlock item(s)</code> — example: <code>/unlock rtl</code></blockquote>"), reply_to=msg.message_id)
        return
    items = _parse_items(ctx.args)
    invalid = [html.escape(i) for i in items if i not in LOCKTYPES]
    if invalid:
        await say(ctx, chat.id, T(f"<blockquote>Invalid lock types: {', '.join(invalid)}</blockquote>"), reply_to=msg.message_id)
        return
    await _apply_unlock(chat.id, items)
    await say(ctx, chat.id, T(f"<blockquote>✅ Unlocked: <code>{', '.join(items)}</code></blockquote>"), reply_to=msg.message_id)


async def approve_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _is_full_admin_for_locks(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with <b>Change Group Info</b> permission can use this.</blockquote>"), reply_to=msg.message_id)
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>❌ Invalid format. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
        return
    name = target.first_name or "User"
    await dbase.approved_add(chat.id, target.id, name)
    _invalidate(chat.id)
    await say(ctx, chat.id, T(f"<blockquote>✅ <b>{html.escape(name)}</b> is now approved. Locks won't apply to them.</blockquote>"), reply_to=msg.message_id)


async def unapprove_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _is_full_admin_for_locks(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with <b>Change Group Info</b> permission can use this.</blockquote>"), reply_to=msg.message_id)
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>❌ Invalid format. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
        return
    name = target.first_name or "User"
    removed = await dbase.approved_remove(chat.id, target.id)
    _invalidate(chat.id)
    txt = (
        f"<blockquote>✅ <b>{html.escape(name)}</b> is no longer approved.</blockquote>"
        if removed
        else f"<blockquote>ℹ️ <b>{html.escape(name)}</b> was not in the approved list.</blockquote>"
    )
    await say(ctx, chat.id, T(txt), reply_to=msg.message_id)


async def unapproveall_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await _is_full_admin_for_locks(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with <b>Change Group Info</b> permission can use this.</blockquote>"), reply_to=msg.message_id)
        return
    approved = await dbase.approved_list(chat.id)
    if not approved:
        await say(ctx, chat.id, T("<blockquote>No approved users in this chat.</blockquote>"), reply_to=msg.message_id)
        return
    token = f"{chat.id}_{msg.message_id}"
    UNAPPROVEALL_PENDING[token] = {"chat_id": chat.id, "user_id": user.id, "time": time.time()}
    panel = rp.quick_panel(
        "Confirmation Needed",
        f"This will remove <b>all {len(approved)}</b> approved users of this chat.\n"
        "Locks will apply to every one of them again. Continue?",
        buttons=[
            rp.row(rp.btn("confirm", f"uaall:y:{token}", style="primary", icon=EMOJI_CONFIRM)),
            rp.row(rp.btn("cancel", f"uaall:n:{token}", style="danger", icon=EMOJI_CANCEL)),
        ],
        fallback_emoji="⚠️",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def unapproveall_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    try:
        _, choice, token = qy.data.split(":", 2)
    except ValueError:
        await qy.answer()
        return

    st = UNAPPROVEALL_PENDING.get(token)
    if not st or time.time() - st["time"] > UNAPPROVEALL_TTL:
        UNAPPROVEALL_PENDING.pop(token, None)
        await qy.answer("This request has expired.", show_alert=True)
        await rp.edit_panel(qy, rp.quick_panel("Expired", "⌛ This request has expired.", fallback_emoji="⌛"))
        return

    chat_id = st["chat_id"]
    uid = qy.from_user.id
    if uid != st["user_id"] and not is_bot_owner(uid):
        await qy.answer("❌ Only the admin who started this can use these buttons!", show_alert=True)
        return

    UNAPPROVEALL_PENDING.pop(token, None)
    if choice == "n":
        await qy.answer()
        await rp.edit_panel(qy, rp.quick_panel("Cancelled", "❌ Approved users are unchanged.", fallback_emoji="❌"))
        return

    approved = await dbase.approved_list(chat_id)
    removed = 0
    for target_id in list(approved.keys()):
        try:
            if await dbase.approved_remove(chat_id, target_id):
                removed += 1
        except Exception:
            continue
    _invalidate(chat_id)
    await qy.answer()
    await rp.edit_panel(
        qy,
        rp.quick_panel("Approved Cleared", f"✅ Removed <b>{removed}</b> approved users.", fallback_emoji="✅"),
    )


async def approved_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    approved = await dbase.approved_list(chat.id)
    if not approved:
        await say(ctx, chat.id, T("<blockquote>No approved users in this chat.</blockquote>"), reply_to=msg.message_id)
        return
    lines = [f"{i}. {html.escape(name)} — <code>{uid}</code>" for i, (uid, name) in enumerate(approved.items(), 1)]
    panel = rp.quick_panel(
        f"Approved Users ({len(approved)})",
        "\n".join(lines),
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        fallback_emoji="✅",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def locks_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    data = await dbase.locks_get(chat.id)
    locks = data.get("locks", set())
    unlocks = data.get("unlocks", set())
    if not locks:
        await say(ctx, chat.id, T("<blockquote>No locks active in this chat. Use <code>.locktypes</code> to view all 34 types.</blockquote>"), reply_to=msg.message_id)
        return
    lines = [f"• <code>{lt}</code>" for lt in sorted(locks)]
    if "all" in locks and unlocks:
        lines.append("\n<b>🔓 Unlocked exceptions:</b>")
        lines.extend(f"• <code>{lt}</code>" for lt in sorted(unlocks))
    panel = rp.quick_panel(
        f"Active Locks ({len(locks)})",
        "\n".join(lines),
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        emoji_id=config.MODULE_EMOJI["locks"],
        fallback_emoji="🔒",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def locktypes_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    await rp.send_panel(ctx, chat.id, build_locktypes_panel(show_back=False), reply_to=msg.message_id)


async def lock_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    data = qy.data.split(":")[1]
    desc = LOCK_DESC.get(data, "No description available.")
    await qy.answer(f"{F(data)}:\n\n{desc}", show_alert=True)


# ───────────────────────── WATCHER ─────────────────────────
async def _bot_can_delete(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int):
    hit, val = _BOTPERM_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    me = ctx.application.bot_data.get("me")
    bot_id = me.id if me else ctx.bot.id
    try:
        bm = await ctx.bot.get_chat_member(chat_id, bot_id)
    except TelegramError:
        return None
    ok = bm.status == ChatMemberStatus.OWNER or bool(getattr(bm, "can_delete_messages", False))
    _BOTPERM_CACHE.set(chat_id, ok)
    return ok


async def _handle_bot_added(update: Update, ctx: ContextTypes.DEFAULT_TYPE, data: dict):
    msg, chat, adder = update.effective_message, update.effective_chat, update.effective_user
    active, unlocked = data.get("locks", set()), data.get("unlocks", set())
    locked = ("bot" in active or "all" in active) and "bot" not in unlocked
    if not locked or adder is None:
        return
    if is_anon_admin(update) or adder.id in data.get("approved", {}):
        return
    if await _is_admin(ctx, chat.id, adder.id):
        return
    me = ctx.application.bot_data.get("me")
    for m in msg.new_chat_members:
        if not m.is_bot or (me and m.id == me.id) or m.id == adder.id:
            continue
        try:
            await ctx.bot.ban_chat_member(chat.id, m.id)
            await ctx.bot.unban_chat_member(chat.id, m.id, only_if_banned=True)
        except TelegramError:
            pass


async def _locks_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    me = ctx.application.bot_data.get("me")
    if me and user.id == me.id:
        return

    data = await _locks_data(chat.id)
    if not data.get("locks"):
        return

    if msg.new_chat_members:
        await _handle_bot_added(update, ctx, data)
        return
    if (
        msg.video_chat_started or msg.video_chat_ended
        or msg.video_chat_participants_invited
        or msg.left_chat_member or msg.pinned_message
    ):
        return

    if is_anon_admin(update):
        return
    if await _is_admin(ctx, chat.id, user.id):
        return
    if user.id in data.get("approved", {}):
        return

    can_delete = await _bot_can_delete(ctx, chat.id)
    if can_delete is None:
        return
    if not can_delete:
        last = ctx.application.bot_data.get(f"warned_lock_{chat.id}", 0)
        if time.time() - last > 3600:
            ctx.application.bot_data[f"warned_lock_{chat.id}"] = time.time()
            await say(ctx, chat.id, T("<blockquote>⚠️ I need <b>Delete Messages</b> permission to enforce locks.</blockquote>"))
        return

    try:
        if await is_message_locked(ctx, chat.id, msg, chat):
            await msg.delete()
    except TelegramError:
        pass


def register(app):
    dual_command(app, "lock", lock_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "unlock", unlock_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "locks", locks_cmd, group_only=True)
    dual_command(app, "locktypes", locktypes_cmd, group_only=False)
    dual_command(app, "approve", approve_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "unapprove", unapprove_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "unapproveall", unapproveall_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "approved", approved_cmd, group_only=True)
    app.add_handler(CallbackQueryHandler(lock_callback, pattern=r"^lockinfo:"))
    app.add_handler(CallbackQueryHandler(unapproveall_callback, pattern=r"^uaall:"))
    app.add_handler(
        MessageHandler(filters.ALL & filters.ChatType.GROUPS, _locks_watcher),
        group=config.LOCKS_GROUP,
    )
