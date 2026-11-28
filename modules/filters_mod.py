"""Rose-style Entity + Media + Rich Message Auto-Reply Filters."""
from __future__ import annotations

import logging
import re

from telegram import (
    ChatMember,
    InlineKeyboardMarkup,
    MessageEntity,
    ReplyParameters,
    Update,
)
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters as tg_filters,
)

import config
import database as dbase
import rich_panel as rp
from common import (
    BTN_RE,
    BUTTON_LADDER,
    T,
    _u16,
    add_to_rows,
    anon_guard,
    esc,
    extract_rich_buttons,
    get_rich_message,
    is_button_extra_error,
    is_group_admin,
    make_button,
    markup_from_rows,
    parse_button_match,
    parse_button_rows,
    say,
    send_rich,
    truncate_text_entities,
)

log = logging.getLogger("filters")

COMMANDS = [
    ("filter", "Set a new auto-reply filter (reply to a message)"),
    ("unfilter", "Remove a filter by keyword"),
    ("filters", "List all filters in this chat"),
    ("unfilterall", "Delete ALL filters in this chat (with confirmation)"),
]

HELP_TXT = (
    "<b>🔍 Filters</b>\n"
    "Auto-reply whenever a keyword appears in chat — preserves all formatting, custom emojis, media, "
    "stickers, rich messages, and inline buttons.\n\n"
    "<b>Commands:</b>\n"
    "• <code>/filter &lt;keyword&gt;</code> — reply to a message to save it\n"
    "• <code>/unfilter &lt;keyword&gt;</code> — delete one filter\n"
    "• <code>/filters</code> — list all filters\n"
    "• <code>/unfilterall</code> — delete all (with Rich Panel confirmation)\n\n"
    "<b>Buttons:</b>\n"
    "<code>[Text](buttonurl://URL)</code> or <code>[Text ~ URL]</code>\n"
    "Same row: <code>:same</code> • Colors: <code>:danger</code> <code>:success</code> <code>:primary</code> • "
    "Disabled: <code>[Soon](buttonurl://disabled)</code>"
)

WRAP_PLAIN_IN_QUOTE = False
BLANK = "\u3164"
_TILDE_BTN_RE = re.compile(r"\[([^\[\]\n~]+?)\s*~\s*((?:https?|tg)://[^\s\]]+)\s*\]", re.I)


def _btn_to_dict(btn):
    ak = getattr(btn, "api_kwargs", None) or {}
    d = {"text": btn.text}
    if btn.url:
        d["url"] = btn.url
    elif ak.get("disabled") is not None or getattr(btn, "disabled", None) is not None:
        d["disabled"] = True
    else:
        return None
    style = getattr(btn, "style", None) or ak.get("style")
    if style:
        d["style"] = style
    icon = getattr(btn, "icon_custom_emoji_id", None) or ak.get("icon_custom_emoji_id")
    if icon:
        d["icon_custom_emoji_id"] = icon
    return d


def _extract_native_buttons(reply_msg):
    if not reply_msg or not reply_msg.reply_markup:
        return None
    markup = reply_msg.reply_markup
    if not hasattr(markup, "inline_keyboard") or not markup.inline_keyboard:
        return None
    rows = []
    for row in markup.inline_keyboard:
        btn_row = [d for d in (_btn_to_dict(btn) for btn in row) if d]
        if btn_row:
            rows.append(btn_row)
    return rows if rows else None


def _extract_buttons(text: str, entities: list):
    entities = entities or []
    if not text:
        return text, entities, []

    matches = [("rose", m) for m in BTN_RE.finditer(text)] + [("tilde", m) for m in _TILDE_BTN_RE.finditer(text)]
    matches.sort(key=lambda x: x[1].start())

    rows, ranges_c = [], []
    last_end = 0
    for kind, m in matches:
        if m.start() < last_end:
            continue
        e_id = None
        if kind == "rose":
            label = m.group(1)
            ls, le = _u16(text[: m.start(1)]), _u16(text[: m.end(1)])
            for ent in entities:
                if ent.get("type") != "custom_emoji":
                    continue
                eo, el = ent.get("offset", 0), ent.get("length", 0)
                if eo >= ls and eo + el <= le:
                    e_id = ent.get("custom_emoji_id")
                    b = label.encode("utf-16-le")
                    rs, re_ = (eo - ls) * 2, (eo - ls + el) * 2
                    label = (b[:rs] + b[re_:]).decode("utf-16-le", errors="ignore")
                    break
            btn, same = parse_button_match(label, m.group(2), from_html=False, custom_emoji_id=e_id)
        else:
            btn, same = parse_button_match(m.group(1), m.group(2).strip(), from_html=False)

        if not btn:
            continue
        add_to_rows(rows, btn, same)

        s, e = m.start(), m.end()
        if s > last_end and text[s - 1] == "\n":
            s -= 1
        ranges_c.append((s, e))
        last_end = e

    if not ranges_c:
        return text, entities, []

    parts, pos = [], 0
    for s, e in ranges_c:
        parts.append(text[pos:s])
        pos = e
    parts.append(text[pos:])
    new_text = "".join(parts).rstrip()
    new_len = _u16(new_text)
    ranges_u = [(_u16(text[:s]), _u16(text[:e])) for s, e in ranges_c]

    def mp(x):
        return x - sum(max(0, min(x, re_) - rs) for rs, re_ in ranges_u)

    new_ents = []
    for ent in entities:
        st = mp(ent["offset"])
        en = min(mp(ent["offset"] + ent["length"]), new_len)
        if en > st:
            d = dict(ent)
            d["offset"], d["length"] = st, en - st
            new_ents.append(d)

    return new_text, new_ents, rows


def _to_entities(items, bot=None):
    out = []
    for d in items or []:
        try:
            out.append(MessageEntity.de_json(d, bot))
        except Exception:
            try:
                out.append(
                    MessageEntity(
                        type=d["type"],
                        offset=d["offset"],
                        length=d["length"],
                        url=d.get("url"),
                        language=d.get("language"),
                        custom_emoji_id=d.get("custom_emoji_id"),
                    )
                )
            except Exception:
                pass
    return [e for e in out if e is not None]


def _merge_kb(*kbs):
    rows = []
    for kb in kbs:
        if kb and kb.inline_keyboard:
            rows.extend(kb.inline_keyboard)
    return InlineKeyboardMarkup(rows) if rows else None


def _get_args(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if ctx.args:
        return ctx.args
    text = update.effective_message.text or ""
    parts = text.split(maxsplit=1)
    return [parts[1].strip()] if len(parts) > 1 else []


# ───────────────────────── commands ─────────────────────────
async def filter_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await say(ctx, chat.id, T("<blockquote>Filters only work inside groups.</blockquote>"), reply_to=msg.message_id)
        return
    if not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>❌ Only admins can set filters.</blockquote>"), reply_to=msg.message_id)
        return

    args = _get_args(update, ctx)
    if not args:
        await say(ctx, chat.id, T("<blockquote>⚠️ Usage: <code>/filter keyword</code> — reply to a message.</blockquote>"), reply_to=msg.message_id)
        return

    keyword = args[0].split()[0].strip().lower()
    reply = msg.reply_to_message
    if not reply:
        await say(ctx, chat.id, T("<blockquote>⚠️ Reply to the message you want me to send as the filter.</blockquote>"), reply_to=msg.message_id)
        return

    data = {
        "v": 2,
        "type": "text",
        "content": "",
        "caption": "",
        "entities": [],
        "buttons": _extract_native_buttons(reply),
        "set_by": user.id,
    }

    def ents_of(entities):
        return [e.to_dict() for e in (entities or [])]

    rich = get_rich_message(reply)
    if rich:
        data.update(type="rich", content="", rich=rich, src_chat=reply.chat_id, src_msg=reply.message_id)
    elif reply.text:
        data.update(type="text", content=reply.text, entities=ents_of(reply.entities))
        lpo = getattr(reply, "link_preview_options", None)
        if lpo is not None and getattr(lpo, "is_disabled", False):
            data["no_preview"] = True
    elif reply.sticker:
        data.update(type="sticker", content=reply.sticker.file_id)
    elif reply.photo:
        data.update(type="photo", content=reply.photo[-1].file_id)
    elif reply.video:
        data.update(type="video", content=reply.video.file_id)
    elif reply.animation:
        data.update(type="animation", content=reply.animation.file_id)
    elif reply.audio:
        data.update(type="audio", content=reply.audio.file_id)
    elif reply.voice:
        data.update(type="voice", content=reply.voice.file_id)
    elif reply.video_note:
        data.update(type="video_note", content=reply.video_note.file_id)
    elif reply.document:
        data.update(type="document", content=reply.document.file_id)
    else:
        await say(ctx, chat.id, T("<blockquote>⚠️ Unsupported message type.</blockquote>"), reply_to=msg.message_id)
        return

    if data["type"] not in ("text", "rich"):
        data["caption"] = reply.caption or ""
        data["entities"] = ents_of(reply.caption_entities)
        if getattr(reply, "has_media_spoiler", False):
            data["spoiler"] = True
        if getattr(reply, "show_caption_above_media", False):
            data["caption_above"] = True

    await dbase.filter_set(chat.id, keyword, data)
    await say(
        ctx,
        chat.id,
        T(f"<blockquote>✅ Filter <b>{esc(keyword)}</b> saved with formatting and buttons.</blockquote>"),
        reply_to=msg.message_id,
    )


async def unfilter_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>❌ Only admins can remove filters.</blockquote>"), reply_to=msg.message_id)
        return
    args = _get_args(update, ctx)
    if not args:
        await say(ctx, chat.id, T("<blockquote>⚠️ Usage: <code>/unfilter keyword</code></blockquote>"), reply_to=msg.message_id)
        return
    keyword = args[0].split()[0].strip().lower()
    deleted = await dbase.filter_delete(chat.id, keyword)
    txt = (
        f"<blockquote>🗑 Filter <b>{esc(keyword)}</b> removed.</blockquote>"
        if deleted
        else f"<blockquote>❓ No filter named <b>{esc(keyword)}</b> in this chat.</blockquote>"
    )
    await say(ctx, chat.id, T(txt), reply_to=msg.message_id)


async def list_filters_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rows = await dbase.filter_list(chat.id)
    if not rows:
        await say(ctx, chat.id, T("<blockquote>No filters set in this chat yet.</blockquote>"), reply_to=msg.message_id)
        return
    lines = [f"• <code>{esc(r['keyword'])}</code> <i>({r.get('type', 'text')})</i>" for r in rows]
    panel = rp.quick_panel(
        f"Filters in this chat — {len(rows)}",
        "\n".join(lines),
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        emoji_id=config.MODULE_EMOJI["filter"],
        fallback_emoji="🔍",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def unfilterall_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not await is_group_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>❌ Only admins can wipe filters.</blockquote>"), reply_to=msg.message_id)
        return
    rows = await dbase.filter_list(chat.id)
    if not rows:
        await say(ctx, chat.id, T("<blockquote>There are no filters to delete.</blockquote>"), reply_to=msg.message_id)
        return
    panel = rp.quick_panel(
        "Confirmation Needed",
        f"This will delete <b>all {len(rows)}</b> filters of this chat.\nThis cannot be undone. Continue?",
        buttons=[
            rp.row(rp.btn("confirm", "unfilterall_yes", style="primary", icon="5990055153879748658")),
            rp.row(rp.btn("cancel", "unfilterall_no", style="danger", icon="5990160522312421883")),
        ],
        fallback_emoji="⚠️",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def unfilterall_confirm_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query:
        return
    user, chat = update.effective_user, update.effective_chat
    if chat.type != ChatType.PRIVATE and not await is_group_admin(ctx, chat.id, user.id):
        await query.answer("❌ Only admins can confirm this.", show_alert=True)
        return
    if query.data == "unfilterall_no":
        await query.answer("Cancelled.")
        await rp.edit_panel(query, rp.quick_panel("Cancelled", "❎ No filters were deleted.", fallback_emoji="❎"))
        return
    if query.data == "unfilterall_yes":
        await query.answer("Deleting…")
        n = await dbase.filter_delete_all(chat.id)
        await rp.edit_panel(query, rp.quick_panel("Filters Cleared", f"🗑 Deleted <b>{n}</b> filter(s) from this chat.", fallback_emoji="🗑"))


# ───────────────────────── trigger ─────────────────────────
_CAPTION_METHODS = {
    "photo": "reply_photo",
    "video": "reply_video",
    "animation": "reply_animation",
    "audio": "reply_audio",
    "voice": "reply_voice",
    "document": "reply_document",
}
_PLAIN_METHODS = {"sticker": "reply_sticker", "video_note": "reply_video_note"}


async def _send_filter(msg, bot, row, icons=True, styles=True):
    ftype = row.get("type", "text")
    if ftype == "rich":
        rich_obj, found = extract_rich_buttons(row.get("rich") or {})
        kb = _merge_kb(markup_from_rows(found, icons, styles), markup_from_rows(row.get("buttons"), icons, styles))
        thread = msg.message_thread_id if getattr(msg, "is_topic_message", False) else None
        await send_rich(bot, msg.chat_id, dict(row, rich=rich_obj), kb, reply_to=msg.message_id, thread_id=thread)
        return

    content = row.get("content", "")
    caption = row.get("caption", "") or ""
    modern = row.get("v") == 2
    text_part = content if ftype == "text" else caption
    entities = row.get("entities") or []
    api_kwargs = {}
    parse_mode = None
    custom_rows = []

    if modern:
        if text_part:
            text_part, entities, custom_rows = _extract_buttons(text_part, entities)
        if WRAP_PLAIN_IN_QUOTE and text_part and not any(
            e.get("type") in ("blockquote", "expandable_blockquote") for e in entities
        ):
            entities = list(entities) + [{"type": "blockquote", "offset": 0, "length": _u16(text_part)}]
        ents = _to_entities(entities, bot)
    else:
        ents = None
        parse_mode = ParseMode.HTML
        if text_part:
            text_part, custom_rows = parse_button_rows(text_part)
        if text_part and "<blockquote" not in text_part:
            text_part = f"<blockquote>{text_part}</blockquote>"

    final_kb = _merge_kb(
        markup_from_rows(custom_rows, icons, styles),
        markup_from_rows(row.get("buttons"), icons, styles),
    )
    base = {
        "reply_markup": final_kb,
        "reply_parameters": ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
    }

    if ftype == "text":
        if not (text_part or "").strip():
            text_part, ents = BLANK, None
        if row.get("no_preview"):
            api_kwargs["link_preview_options"] = {"is_disabled": True}
        kw = dict(base, parse_mode=parse_mode)
        if ents:
            kw["entities"] = ents
        if api_kwargs:
            kw["api_kwargs"] = api_kwargs
        try:
            await msg.reply_text(text_part, **kw)
        except BadRequest as e:
            if text_part == BLANK and "empty" in str(e).lower():
                await msg.reply_text("\u2800", **kw)
            else:
                raise
        return

    if ftype in _PLAIN_METHODS:
        await getattr(msg, _PLAIN_METHODS[ftype])(content, **base)
        return

    method = _CAPTION_METHODS.get(ftype)
    if not method:
        return
    if row.get("spoiler") and ftype in ("photo", "video", "animation"):
        api_kwargs["has_spoiler"] = True
    if row.get("caption_above") and text_part and ftype in ("photo", "video", "animation"):
        api_kwargs["show_caption_above_media"] = True

    if text_part and _u16(text_part) > 1024:
        text_part, entities = truncate_text_entities(text_part, entities, 1024)
        ents = _to_entities(entities, bot) if modern else None

    kw = dict(base, caption=text_part or None, parse_mode=parse_mode)
    if ents and text_part:
        kw["caption_entities"] = ents
    if api_kwargs:
        kw["api_kwargs"] = api_kwargs

    try:
        await getattr(msg, method)(content, **kw)
    except BadRequest as e:
        if "caption" in str(e).lower() and "long" in str(e).lower():
            kw["caption"] = re.sub(r"<[^>]+>", "", text_part or "")[:1000] + "..."
            kw.pop("caption_entities", None)
            kw["parse_mode"] = None
            await getattr(msg, method)(content, **kw)
        else:
            raise


async def trigger_filter(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    text = msg.text or msg.caption
    if not text or text.startswith(("/", ".")):
        return
    words = set(re.findall(r"@?\w+", text.lower()))
    if not words:
        return

    for word in words:
        row = await dbase.filter_get(chat.id, word)
        if not row and word.startswith("@"):
            row = await dbase.filter_get(chat.id, word[1:])
        if not row and not word.startswith("@"):
            row = await dbase.filter_get(chat.id, f"@{word}")
        if not row:
            continue

        try:
            for i, (icons, styles) in enumerate(BUTTON_LADDER):
                try:
                    await _send_filter(msg, ctx.bot, row, icons=icons, styles=styles)
                    break
                except BadRequest as e:
                    if i == len(BUTTON_LADDER) - 1 or not is_button_extra_error(e):
                        raise
        except Exception as e:
            log.error("filter send failed [%s/%s]: %s", chat.id, word, e)
        break


def register(app: Application):
    app.add_handler(
        MessageHandler(tg_filters.Regex(r"^[./]filter(?:\s+(.+))?$") & tg_filters.ChatType.GROUPS, anon_guard(filter_cmd)),
        group=0,
    )
    app.add_handler(
        MessageHandler(tg_filters.Regex(r"^[./]unfilterall$") & tg_filters.ChatType.GROUPS, anon_guard(unfilterall_cmd)),
        group=0,
    )
    app.add_handler(
        MessageHandler(tg_filters.Regex(r"^[./]unfilter(?:\s+(.+))?$") & tg_filters.ChatType.GROUPS, anon_guard(unfilter_cmd)),
        group=0,
    )
    app.add_handler(
        MessageHandler(tg_filters.Regex(r"^[./]filters$") & tg_filters.ChatType.GROUPS, list_filters_cmd),
        group=0,
    )
    app.add_handler(CallbackQueryHandler(unfilterall_confirm_cb, pattern=r"^unfilterall_(yes|no)$"), group=0)
    app.add_handler(
        MessageHandler((tg_filters.TEXT | tg_filters.CAPTION) & tg_filters.ChatType.GROUPS, trigger_filter),
        group=config.FILTERS_GROUP,
    )
