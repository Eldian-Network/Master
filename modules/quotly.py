"""Quotly Module: /q (and /qt for custom owner quotes) — Pure PTB v22 + httpx + multi-API fallback."""
from __future__ import annotations

import base64
import logging
import os
import tempfile
import uuid
from contextlib import suppress
from random import choice
from types import SimpleNamespace

import httpx
from telegram import Message, ReplyParameters, Update
from telegram.constants import MessageOriginType
from telegram.error import TelegramError
from telegram.ext import ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import dual_command, esc, is_bot_owner

log = logging.getLogger("quotly")

ALL_COLORS = [
    "#1b1429",
    "#FFFFFF",
    "#FF5733",
    "#33FF57",
    "#3357FF",
    "#9C27B0",
    "#2196F3",
    "#FF9800",
    "#607D8B",
    "#E91E63",
    "#4CAF50",
]
ANIMATION_STYLES = ("slide", "fade", "pop", "bounce")

FALLBACK_APIS = (
    "https://tough-lillian-sungjinw04-79e2ecdb.koyeb.app/generate",
    "https://qoute-api-akashpattnaik.koyeb.app/generate",
    "https://bot.lyo.su/quote/generate",
)

_ENTITY_MAP = {
    "mention": "mention",
    "bold": "bold",
    "italic": "italic",
    "underline": "underline",
    "strikethrough": "strikethrough",
    "code": "code",
    "pre": "pre",
    "text_link": "text_link",
    "text_mention": "text_mention",
    "custom_emoji": "custom_emoji",
}

HELP_TXT = (
    "<b>💬 Quotly — Message Quotes</b>\n\n"
    "• <code>/q</code> — reply to any message to turn it into a quote sticker\n"
    "• <code>/q &lt;color&gt;</code> — custom background color (e.g. <code>/q #FF5733</code> or <code>/q random</code>)\n"
    "• <code>/q r</code> — include the replied-to message inside the quote bubble\n"
    "• <code>/q -anim [-slide|-fade|-pop|-bounce]</code> — create an animated quote\n"
    "• <code>/q -img &lt;url&gt;</code> — use a custom background image URL\n"
    "• <code>/q @username</code> — attribute quote to a specific user\n\n"
    "<b>Custom Quotes (Owner):</b>\n"
    "• <code>/qt &lt;text&gt; [-bg color] [-img url] [-size N] [-color hex] [-bold] [-anim] [-u @user]</code>"
)

COMMANDS = [
    ("q", "Generate a quote sticker from a replied message"),
]


def _extract_sender_from_message(msg: Message):
    """Extract sender attributes handling PTB v22 forward_origin + normal messages."""
    fo = getattr(msg, "forward_origin", None)
    if fo is not None:
        otype = getattr(fo, "type", None)
        if otype == MessageOriginType.USER and getattr(fo, "sender_user", None):
            u = fo.sender_user
            return u.id, u.first_name or "User", u.last_name, u.username
        if otype == MessageOriginType.HIDDEN_USER:
            return 0, getattr(fo, "sender_user_name", None) or "Hidden User", None, None
        if otype == MessageOriginType.CHAT and getattr(fo, "sender_chat", None):
            c = fo.sender_chat
            return c.id, c.title or "Chat", None, c.username
        if otype == MessageOriginType.CHANNEL and getattr(fo, "chat", None):
            c = fo.chat
            return c.id, c.title or "Channel", None, c.username

    u = msg.from_user
    if u:
        return u.id, u.first_name or "User", u.last_name, u.username
    sc = msg.sender_chat
    if sc:
        return sc.id, sc.title or "Channel", None, sc.username
    return 0, "Deleted Account", None, None


def _format_quote_message(
    msg: Message,
    *,
    reply_msg: Message | None = None,
    sender=None,
    custom_text: str | None = None,
    style_options: dict | None = None,
) -> dict:
    if sender is not None:
        sid = getattr(sender, "id", 0) or 0
        fname = getattr(sender, "first_name", None) or "User"
        lname = getattr(sender, "last_name", None)
        uname = getattr(sender, "username", None)
    else:
        sid, fname, lname, uname = _extract_sender_from_message(msg)

    full_name = f"{fname} {lname}".strip() if lname else fname

    reply_dict: dict = {}
    if reply_msg is not None:
        rid, rfname, rlname, _ = _extract_sender_from_message(reply_msg)
        reply_dict = {
            "name": f"{rfname} {rlname}".strip() if rlname else rfname,
            "text": reply_msg.text or reply_msg.caption or "",
            "chatId": rid or (reply_msg.chat.id if reply_msg.chat else 0),
        }

    entities: list[dict] = []
    raw_entities = (msg.entities or ()) if custom_text is None else ()
    for ent in raw_entities:
        etype = str(ent.type).lower()
        if etype in _ENTITY_MAP:
            item: dict = {
                "offset": ent.offset,
                "length": ent.length,
                "type": _ENTITY_MAP[etype],
            }
            if etype == "text_link" and ent.url:
                item["url"] = ent.url
            elif etype == "text_mention" and ent.user:
                item["user"] = {
                    "id": ent.user.id,
                    "first_name": ent.user.first_name,
                    "last_name": ent.user.last_name,
                    "username": ent.user.username,
                }
            elif etype == "custom_emoji" and getattr(ent, "custom_emoji_id", None):
                item["custom_emoji_id"] = ent.custom_emoji_id
            entities.append(item)

    payload: dict = {
        "entities": entities,
        "chatId": sid,
        "avatar": True,
        "from": {
            "id": sid,
            "first_name": fname or "Deleted Account",
            "last_name": lname or "",
            "username": uname or "",
            "language_code": "en",
            "title": full_name,
            "name": full_name or "Unknown",
            "type": "private",
        },
        "text": custom_text if custom_text is not None else (msg.text or msg.caption or ""),
        "replyMessage": reply_dict,
    }
    if style_options:
        payload.update(style_options)
    return payload


async def generate_quote_bytes(
    messages: list[Message],
    *,
    reply_msg: Message | None = None,
    bg: str | None = None,
    sender=None,
    custom_text: str | None = None,
    style_options: dict | None = None,
    animated: bool = False,
    animation_style: str | None = None,
    bg_image: str | None = None,
) -> tuple[bytes, str]:
    """Call Quotly APIs in fallback order and return `(image_bytes, extension)`."""
    if not bg and not bg_image:
        bg = "#1b1429"
    out_fmt = "gif" if animated else "webp"

    content: dict = {
        "type": "quote",
        "format": out_fmt,
        "width": 512,
        "height": 768,
        "scale": 2,
        "messages": [
            _format_quote_message(
                m,
                reply_msg=reply_msg if i == 0 else None,
                sender=sender,
                custom_text=custom_text if i == 0 else None,
                style_options=style_options if i == 0 else None,
            )
            for i, m in enumerate(messages)
        ],
    }
    if bg_image:
        content["backgroundImage"] = bg_image
    else:
        content["backgroundColor"] = bg
    if animated:
        content["animated"] = True
        if animation_style in ANIMATION_STYLES:
            content["animationStyle"] = animation_style
    if config.BOT_TOKEN:
        content["botToken"] = config.BOT_TOKEN

    last_err = "All quote APIs failed."
    async with httpx.AsyncClient(
        timeout=25.0,
        follow_redirects=True,
        headers={"User-Agent": config.GLOBAL_USER_AGENT},
    ) as client:
        for api_url in FALLBACK_APIS:
            try:
                resp = await client.post(api_url, json=content)
                data = resp.json()
                if isinstance(data, dict) and data.get("ok") and data.get("result", {}).get("image"):
                    raw_b64 = data["result"]["image"]
                    return base64.b64decode(raw_b64.encode("utf-8")), out_fmt
                last_err = f"Quote API error ({api_url}): {str(data)[:160]}"
            except Exception as e:
                last_err = f"Quote API failed ({api_url}): {e}"
                continue

    raise RuntimeError(last_err)


async def _resolve_sender_token(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, token: str):
    tok = token.strip()
    if tok.isdigit():
        uid = int(tok)
        with suppress(Exception):
            m = await ctx.bot.get_chat_member(chat_id, uid)
            return m.user
        doc = await dbase.get_user(uid)
        if doc:
            return SimpleNamespace(
                id=uid,
                first_name=doc.get("first_name") or str(uid),
                last_name=None,
                username=doc.get("username"),
            )
    elif tok.startswith("@"):
        doc = await dbase.find_user_by_username(tok)
        if doc and doc.get("user_id"):
            return SimpleNamespace(
                id=int(doc["user_id"]),
                first_name=doc.get("first_name") or tok.lstrip("@"),
                last_name=None,
                username=doc.get("username"),
            )
    return None


def _status_id(sent_msg) -> int | None:
    if sent_msg is None:
        return None
    if isinstance(sent_msg, dict):
        return sent_msg.get("message_id")
    return getattr(sent_msg, "message_id", None)


async def _send_quote_output(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    img_bytes: bytes,
    ext: str,
    reply_to_id: int,
) -> None:
    with tempfile.TemporaryDirectory() as td:
        fpath = os.path.join(td, f"quote_{uuid.uuid4().hex[:8]}.{ext}")
        with open(fpath, "wb") as fh:
            fh.write(img_bytes)
        rp_arg = ReplyParameters(message_id=reply_to_id, allow_sending_without_reply=True)
        with open(fpath, "rb") as fh:
            try:
                if ext == "gif":
                    await ctx.bot.send_animation(chat_id, animation=fh, filename=f"quote.{ext}", reply_parameters=rp_arg)
                else:
                    await ctx.bot.send_sticker(chat_id, sticker=fh, reply_parameters=rp_arg)
                return
            except TelegramError:
                pass
        with open(fpath, "rb") as fh:
            await ctx.bot.send_document(chat_id, document=fh, filename=f"quote.{ext}", reply_parameters=rp_arg)


# ───────────────────────── /q ─────────────────────────
async def quote_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Quotly", "Please reply to a message with <code>/q</code> to generate a quote.", fallback_emoji="💬"),
            reply_to=msg.message_id,
        )
        return

    parts_raw = (msg.text or "").split(None, 1)
    match = parts_raw[1].strip() if len(parts_raw) > 1 else ""

    animated = False
    animation_style = None
    bg_image = None

    if "-anim" in match:
        animated = True
        match = match.replace("-anim", "").strip()
        for style in ANIMATION_STYLES:
            if f"-{style}" in match:
                animation_style = style
                match = match.replace(f"-{style}", "").strip()

    if "-img" in match:
        p = match.split("-img", 1)
        match = p[0].strip()
        if len(p) > 1 and p[1].strip():
            bg_image = p[1].strip().split()[0]
            if not bg_image.startswith(("http://", "https://")):
                bg_image = "https://" + bg_image

    include_reply = False
    if match:
        toks = match.split(maxsplit=1)
        if toks[0].lower() in ("r", "reply"):
            include_reply = True
            match = toks[1] if len(toks) > 1 else ""

    custom_sender = None
    bg_color = None
    if match:
        toks = match.split(maxsplit=1)
        if toks[0].startswith("@") or toks[0].isdigit():
            custom_sender = await _resolve_sender_token(ctx, chat.id, toks[0])
            bg_color = toks[1].strip() if len(toks) > 1 else None
        else:
            bg_color = toks[0].strip()

    if bg_color and bg_color.lower() == "random":
        bg_color = choice(ALL_COLORS)

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Quotly", "🔄 Generating quote sticker...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    sid = _status_id(status)

    try:
        img_bytes, ext = await generate_quote_bytes(
            [rep],
            reply_msg=rep.reply_to_message if include_reply else None,
            bg=bg_color,
            sender=custom_sender,
            animated=animated,
            animation_style=animation_style,
            bg_image=bg_image,
        )
        await _send_quote_output(ctx, chat.id, img_bytes, ext, msg.message_id)
        if sid:
            with suppress(TelegramError):
                await ctx.bot.delete_message(chat.id, sid)
    except Exception as e:
        if sid:
            with suppress(Exception):
                await rp.edit_message_panel(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Quote Failed", f"❌ <code>{esc(e)}</code>", fallback_emoji="🔥"),
                )


# ───────────────────────── /qt (Owner Custom Quote) ─────────────────────────
async def custom_quote_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    rep = msg.reply_to_message
    if not rep:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Custom Quote", "Please reply to a message with <code>/qt &lt;custom text&gt;</code>.", fallback_emoji="💬"),
            reply_to=msg.message_id,
        )
        return

    parts_raw = (msg.text or "").split(None, 1)
    if len(parts_raw) < 2 or not parts_raw[1].strip():
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Custom Quote", "Please provide custom text: <code>/qt I never said that!</code>", fallback_emoji="💬"),
            reply_to=msg.message_id,
        )
        return

    custom_text = parts_raw[1].strip()
    bg_color = None
    bg_image = None
    style_options: dict = {}
    animated = False
    animation_style = None
    custom_sender = None

    if " -bg " in custom_text:
        left, right = custom_text.split(" -bg ", 1)
        tok = right.strip().split()[0]
        rest = right.strip()[len(tok) :].strip()
        custom_text = f"{left.strip()} {rest}".strip()
        bg_color = choice(ALL_COLORS) if tok.lower() == "random" else tok

    if " -img " in custom_text:
        left, right = custom_text.split(" -img ", 1)
        tok = right.strip().split()[0]
        rest = right.strip()[len(tok) :].strip()
        custom_text = f"{left.strip()} {rest}".strip()
        bg_image = tok if tok.startswith(("http://", "https://")) else f"https://{tok}"
        bg_color = None

    if " -size " in custom_text:
        left, right = custom_text.split(" -size ", 1)
        tok = right.strip().split()[0]
        rest = right.strip()[len(tok) :].strip()
        custom_text = f"{left.strip()} {rest}".strip()
        if tok.isdigit():
            style_options["fontSize"] = int(tok)

    if " -color " in custom_text:
        left, right = custom_text.split(" -color ", 1)
        tok = right.strip().split()[0]
        rest = right.strip()[len(tok) :].strip()
        custom_text = f"{left.strip()} {rest}".strip()
        style_options["textColor"] = tok

    if "-bold" in custom_text:
        custom_text = custom_text.replace("-bold", "").strip()
        style_options["bold"] = True

    if "-anim" in custom_text:
        animated = True
        custom_text = custom_text.replace("-anim", "").strip()
        for style in ANIMATION_STYLES:
            if f"-{style}" in custom_text:
                animation_style = style
                custom_text = custom_text.replace(f"-{style}", "").strip()

    if " -u " in custom_text:
        left, right = custom_text.split(" -u ", 1)
        tok = right.strip().split()[0]
        rest = right.strip()[len(tok) :].strip()
        custom_text = f"{left.strip()} {rest}".strip()
        custom_sender = await _resolve_sender_token(ctx, chat.id, tok)

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Custom Quote", "🔄 Creating custom quote...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    sid = _status_id(status)

    try:
        img_bytes, ext = await generate_quote_bytes(
            [rep],
            bg=bg_color,
            sender=custom_sender,
            custom_text=custom_text,
            style_options=style_options or None,
            animated=animated,
            animation_style=animation_style,
            bg_image=bg_image,
        )
        await _send_quote_output(ctx, chat.id, img_bytes, ext, rep.message_id)
        if sid:
            with suppress(TelegramError):
                await ctx.bot.delete_message(chat.id, sid)
    except Exception as e:
        if sid:
            with suppress(Exception):
                await rp.edit_message_panel(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Custom Quote Failed", f"❌ <code>{esc(e)}</code>", fallback_emoji="🔥"),
                )


def register(app):
    dual_command(app, "q", quote_cmd, group_only=False)
    dual_command(app, "qt", custom_quote_cmd, group_only=False)
