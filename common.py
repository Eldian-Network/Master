"""Shared utilities: bold-italic font schema, HTML/Rich helpers, Rose buttons, dual commands, cached permissions."""
from __future__ import annotations

import copy
import html
import inspect
import logging
import re
from dataclasses import dataclass
from functools import wraps
from typing import Any, Callable

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import config
import database as dbase
from cache import TTLCache
from resilience import CMD_THROTTLE
from richtext import _raw_rich

log = logging.getLogger("common")

# ───────────────────────── FONT SCHEMA ─────────────────────────
_FANCY_MAP: dict[str, str] = {}
for _n, _f in zip("abcdefghijklmnopqrstuvwxyz", "𝒂𝒃𝒄𝒅𝒆𝒇𝒈𝒉𝒊𝒋𝒌𝒍𝒎𝒏𝒐𝒑𝒒𝒓𝒔𝒕𝒖𝒗𝒘𝒙𝒚𝒛"):
    _FANCY_MAP[_n] = _f
for _n, _f in zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "𝑨𝑩𝑪𝑫𝑬𝑭𝑮𝑯𝑰𝑱𝑲𝑳𝑴𝑵𝑶𝑷𝑸𝑹𝑺𝑻𝑼𝑽𝑾𝑿𝒀𝒁"):
    _FANCY_MAP[_n] = _f

_FANCY_TRANS = str.maketrans(_FANCY_MAP)

_HTML_TOKEN_RE = re.compile(
    r"(<tg-emoji\b[^>]*>.*?</tg-emoji>"
    r"|<code\b[^>]*>.*?</code>"
    r"|<pre\b[^>]*>.*?</pre>"
    r"|<[^>]+>"
    r"|&[a-zA-Z0-9#]+;"
    r"|https?://\S+"
    r"|tg://\S+"
    r"|@[A-Za-z0-9_]{3,})",
    re.DOTALL | re.IGNORECASE,
)

# Longest-first regex for the configured premium custom emojis (handles VS16 variants like ⭐️ / ❤️ / ✉️)
_PREMIUM_EMOJI_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(config.PREMIUM_EMOJIS.keys(), key=len, reverse=True))
)


def upgrade_premium_emojis_html(text: str) -> str:
    """Replace standard emojis present in config.PREMIUM_EMOJIS with <tg-emoji> tags."""
    if not text:
        return text
    return _PREMIUM_EMOJI_RE.sub(
        lambda m: f'<tg-emoji emoji-id="{config.PREMIUM_EMOJIS[m.group(0)]}">{m.group(0)}</tg-emoji>',
        text,
    )


def F(text: Any) -> str:
    """Convert plain ASCII letters into the mathematical bold-italic font schema."""
    s = str(text if text is not None else "")
    if not config.RICH_FANCY:
        return s
    return s.translate(_FANCY_TRANS)


def T(template: str, **kwargs: Any) -> str:
    """HTML-safe bold-italic formatter + automatic premium emoji upgrade, preserving tags/code/URLs/@mentions."""
    text = template.format(**kwargs) if kwargs else str(template)
    parts = _HTML_TOKEN_RE.split(text)
    out: list[str] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            out.append(part)
        else:
            transformed = part.translate(_FANCY_TRANS) if config.RICH_FANCY else part
            out.append(upgrade_premium_emojis_html(transformed))
    return "".join(out)


def q(text: str, expandable: bool = False) -> str:
    """Wrap text in a Telegram HTML blockquote (no-op if already wrapped)."""
    stripped = text.strip()
    if stripped.startswith("<blockquote") and stripped.endswith("</blockquote>"):
        return text
    tag = "<blockquote expandable>" if expandable else "<blockquote>"
    return f"{tag}{text}</blockquote>"


def esc(text: Any) -> str:
    """HTML-escape arbitrary text safely."""
    return html.escape(str(text if text is not None else ""))


def pe(emoji_id: str | None, fallback: str = "✨") -> str:
    """Build a Telegram custom premium emoji HTML tag."""
    if not emoji_id:
        return fallback
    return f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>'


def mention(user_or_id: Any, name: str | None = None) -> str:
    """Return an HTML user mention link with bold-italic display name."""
    if hasattr(user_or_id, "id"):
        uid = int(user_or_id.id)
        display = getattr(user_or_id, "first_name", None) or getattr(user_or_id, "full_name", None) or str(uid)
    else:
        uid = int(user_or_id)
        display = str(name or uid)
    safe = html.escape(str(display))
    return f'<a href="tg://user?id={uid}">{F(safe)}</a>'


# ───────────────────────── STYLED BUTTON BUILDER ─────────────────────────
_BTN_PARAMS = set(inspect.signature(InlineKeyboardButton.__init__).parameters)
BUTTON_LADDER: list[tuple[bool, bool]] = [(True, True), (False, True), (False, False)]

BTN_RE = re.compile(
    r"\[([^\[\]\n]+?)\]\(buttonurl://([^\s\)]+)\)",
    re.IGNORECASE,
)


def make_button(
    text: str,
    *,
    url: str | None = None,
    callback_data: str | None = None,
    style: str | None = None,
    icon_custom_emoji_id: str | None = None,
    disabled: bool = False,
) -> InlineKeyboardButton:
    """Build an InlineKeyboardButton supporting style, icon_custom_emoji_id, and disabled."""
    kwargs: dict[str, Any] = {}
    api_kwargs: dict[str, Any] = {}

    if disabled:
        kwargs["callback_data"] = "noop"
        api_kwargs["disabled"] = True
    elif url is not None:
        kwargs["url"] = url
    elif callback_data is not None:
        kwargs["callback_data"] = callback_data
    else:
        kwargs["callback_data"] = "noop"

    if style:
        if "style" in _BTN_PARAMS:
            kwargs["style"] = style
        else:
            api_kwargs["style"] = style

    if icon_custom_emoji_id:
        if "icon_custom_emoji_id" in _BTN_PARAMS:
            kwargs["icon_custom_emoji_id"] = str(icon_custom_emoji_id)
        else:
            api_kwargs["icon_custom_emoji_id"] = str(icon_custom_emoji_id)

    if api_kwargs:
        kwargs["api_kwargs"] = api_kwargs

    return InlineKeyboardButton(text=str(text), **kwargs)


def B(
    label: str,
    callback_data: str | None = None,
    *,
    url: str | None = None,
    style: str | None = None,
    icon: str | None = None,
    fancy: bool = True,
) -> InlineKeyboardButton:
    text = F(label) if fancy else str(label)
    return make_button(
        text,
        url=url,
        callback_data=callback_data,
        style=style,
        icon_custom_emoji_id=icon,
    )


def strip_button_icons(markup: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup | None:
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for btn in row:
            d = btn.to_dict()
            d.pop("icon_custom_emoji_id", None)
            style = d.pop("style", None)
            text = d.pop("text", "")
            cb = d.pop("callback_data", None)
            url = d.pop("url", None)
            new_row.append(B(text, cb, url=url, style=style, icon=None, fancy=False))
        rows.append(new_row)
    return InlineKeyboardMarkup(rows)


def strip_custom_emojis(text: str) -> str:
    return re.sub(r'<tg-emoji\s+emoji-id="[^"]+">(.*?)</tg-emoji>', r"\1", text, flags=re.DOTALL)


# ───────────────────────── ROSE-STYLE BUTTON PARSER (FILTERS & WELCOME) ─────────────────────────
def _u16(s: str) -> int:
    """UTF-16 code-unit length (Telegram entity offset unit)."""
    return len((s or "").encode("utf-16-le")) // 2


def html_to_plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or ""))


def truncate_text_entities(text: str, entities: list[dict], limit: int) -> tuple[str, list[dict]]:
    if _u16(text) <= limit:
        return text, entities
    raw = text.encode("utf-16-le")[: max(0, (limit - 1) * 2)]
    cut = raw.decode("utf-16-le", errors="ignore") + "…"
    cut_u16 = _u16(cut)
    out_ents = []
    for ent in entities or []:
        st = int(ent.get("offset", 0))
        ln = int(ent.get("length", 0))
        if st >= cut_u16:
            continue
        new_ln = min(ln, cut_u16 - st)
        if new_ln > 0:
            d = dict(ent)
            d["length"] = new_ln
            out_ents.append(d)
    return cut, out_ents


def parse_button_match(
    label: str,
    raw_target: str,
    *,
    from_html: bool = True,
    custom_emoji_id: str | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Parse `[Label](buttonurl://URL[:same][:danger|:success|:primary][:emoji_id])`."""
    lbl = html_to_plain(label).strip() if from_html else label.strip()
    if from_html and not custom_emoji_id:
        em = re.search(r'<tg-emoji\s+emoji-id="(\d+)">', label)
        if em:
            custom_emoji_id = em.group(1)

    target = html.unescape(raw_target).strip()
    same = False
    style: str | None = None
    icon = custom_emoji_id
    disabled = False

    # Peel trailing modifiers (:same, :danger, :success, :primary, :<15-20 digit emoji id>)
    while True:
        m = re.search(r":(same|danger|success|primary|\d{15,22})$", target, re.IGNORECASE)
        if not m:
            break
        tok = m.group(1).lower()
        target = target[: m.start()]
        if tok == "same":
            same = True
        elif tok in ("danger", "success", "primary"):
            style = tok
        elif tok.isdigit():
            icon = tok

    if target.lower() == "disabled":
        disabled = True
        url = None
    else:
        if target.startswith("t.me/"):
            target = "https://" + target
        elif not re.match(r"^(?:https?|tg)://", target, re.IGNORECASE):
            if "." in target and " " not in target:
                target = "https://" + target
            else:
                return None, False
        url = target

    if not lbl:
        lbl = "Link"

    btn_dict: dict[str, Any] = {"text": lbl}
    if disabled:
        btn_dict["disabled"] = True
    else:
        btn_dict["url"] = url
    if style:
        btn_dict["style"] = style
    if icon:
        btn_dict["icon_custom_emoji_id"] = str(icon)
    return btn_dict, same


def add_to_rows(rows: list[list[dict]], btn: dict, same: bool) -> None:
    if same and rows and len(rows[-1]) < 4:
        rows[-1].append(btn)
    else:
        rows.append([btn])


def parse_button_rows(text: str) -> tuple[str, list[list[dict]]]:
    """Extract all Rose-style buttons from text and return (clean_text, button_rows)."""
    if not text:
        return "", []
    rows: list[list[dict]] = []

    def _repl(m):
        btn, same = parse_button_match(m.group(1), m.group(2), from_html=True)
        if not btn:
            return m.group(0)
        add_to_rows(rows, btn, same)
        return ""

    cleaned = BTN_RE.sub(_repl, text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, rows


def markup_from_rows(
    rows: list[list[dict]] | None, icons: bool = True, styles: bool = True
) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    kb_rows = []
    for row in rows:
        btns = []
        for d in row:
            if not isinstance(d, dict):
                continue
            btns.append(
                make_button(
                    d.get("text", "Link"),
                    url=d.get("url"),
                    callback_data=d.get("callback_data"),
                    style=d.get("style") if styles else None,
                    icon_custom_emoji_id=d.get("icon_custom_emoji_id") if icons else None,
                    disabled=bool(d.get("disabled")),
                )
            )
        if btns:
            kb_rows.append(btns)
    return InlineKeyboardMarkup(kb_rows) if kb_rows else None


def is_button_extra_error(exc: Exception) -> bool:
    s = str(exc).lower()
    return any(k in s for k in ("emoji", "icon_custom_emoji", "style", "button", "disabled"))


async def send_with_fallback(attempt_fn: Callable, rows: list[list[dict]] | None):
    """Run attempt_fn(kb) stepping down BUTTON_LADDER if Telegram rejects icons/styles."""
    if not rows:
        return await attempt_fn(None)
    for i, (icons, styles) in enumerate(BUTTON_LADDER):
        kb = markup_from_rows(rows, icons=icons, styles=styles)
        try:
            return await attempt_fn(kb)
        except BadRequest as e:
            if i == len(BUTTON_LADDER) - 1 or not is_button_extra_error(e):
                raise


# ───────────────────────── RICH MESSAGE PASS-THROUGH HELPERS ─────────────────────────
def get_rich_message(msg) -> dict[str, Any] | None:
    return _raw_rich(msg)


def map_strings(obj: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [map_strings(x, fn) for x in obj]
    if isinstance(obj, dict):
        return {k: (fn(v) if k == "text" and isinstance(v, str) else map_strings(v, fn)) for k, v in obj.items()}
    return obj


def extract_rich_buttons(rich_obj: dict[str, Any]) -> tuple[dict[str, Any], list[list[dict]]]:
    cloned = copy.deepcopy(rich_obj)
    found: list[list[dict]] = []

    def _clean(o: Any):
        if isinstance(o, dict):
            if isinstance(o.get("text"), str) and "buttonurl://" in o["text"].lower():
                new_txt, rows = parse_button_rows(o["text"])
                o["text"] = new_txt
                found.extend(rows)
            for v in o.values():
                _clean(v)
        elif isinstance(o, list):
            for x in o:
                _clean(x)

    _clean(cloned)
    return cloned, found


async def send_rich(
    bot,
    chat_id: int,
    row: dict[str, Any],
    kb: InlineKeyboardMarkup | None = None,
    *,
    reply_to: int | None = None,
    thread_id: int | None = None,
):
    """Send a saved Bot API 10.1+ rich message, falling back to copy_message or HTML text."""
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": row.get("rich") or {},
    }
    if kb is not None:
        payload["reply_markup"] = kb.to_dict()
    if reply_to:
        payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    if thread_id:
        payload["message_thread_id"] = thread_id
    try:
        return await bot._post("sendRichMessage", payload)
    except Exception:
        if row.get("src_chat") and row.get("src_msg"):
            return await bot.copy_message(
                chat_id,
                row["src_chat"],
                row["src_msg"],
                reply_markup=kb,
            )
        # Render plain text fallback from blocks
        texts: list[str] = []

        def _collect(o):
            if isinstance(o, dict):
                if isinstance(o.get("text"), str) and o["text"].strip():
                    texts.append(o["text"].strip())
                for v in o.values():
                    _collect(v)
            elif isinstance(o, list):
                for x in o:
                    _collect(x)

        _collect(row.get("rich") or {})
        fallback_txt = "\n\n".join(texts) or "✨"
        return await bot.send_message(
            chat_id,
            q(esc(fallback_txt)),
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )


# ───────────────────────── SAFE SEND HELPER ─────────────────────────
def private_effect_kwargs(chat_id: int) -> dict[str, Any]:
    """Attach message_effect_id automatically on every private DM reply (chat_id > 0)."""
    if (
        isinstance(chat_id, int)
        and not isinstance(chat_id, bool)
        and chat_id > 0
        and config.PRIVATE_MESSAGE_EFFECT_ID
    ):
        return {"message_effect_id": config.PRIVATE_MESSAGE_EFFECT_ID}
    return {}


async def say(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    *,
    reply_to: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
    kb: InlineKeyboardMarkup | None = None,
    parse_mode: str = ParseMode.HTML,
    disable_web_page_preview: bool = True,
):
    """Send an HTML message with private message_effect_id and graceful fallback."""
    markup = reply_markup if reply_markup is not None else kb
    kwargs: dict[str, Any] = {
        "parse_mode": parse_mode,
        "disable_web_page_preview": disable_web_page_preview,
        **private_effect_kwargs(chat_id),
    }
    if reply_to:
        kwargs["reply_parameters"] = ReplyParameters(
            message_id=reply_to, allow_sending_without_reply=True
        )
    if markup is not None:
        kwargs["reply_markup"] = markup

    try:
        return await ctx.bot.send_message(chat_id, text, **kwargs)
    except BadRequest as e:
        err_l = str(e).lower()
        if "effect" in err_l and "message_effect_id" in kwargs:
            kwargs.pop("message_effect_id", None)
            try:
                return await ctx.bot.send_message(chat_id, text, **kwargs)
            except BadRequest as e2:
                e = e2
        if is_button_extra_error(e):
            cleaned_text = strip_custom_emojis(text)
            if markup is not None:
                kwargs["reply_markup"] = strip_button_icons(markup)
            try:
                return await ctx.bot.send_message(chat_id, cleaned_text, **kwargs)
            except BadRequest:
                if isinstance(markup, InlineKeyboardMarkup):
                    plain_rows = [
                        [
                            InlineKeyboardButton(
                                text=b.text,
                                callback_data=b.callback_data,
                                url=b.url,
                            )
                            for b in row
                        ]
                        for row in markup.inline_keyboard
                    ]
                    kwargs["reply_markup"] = InlineKeyboardMarkup(plain_rows)
                return await ctx.bot.send_message(chat_id, cleaned_text, **kwargs)
        raise


# ───────────────────────── DUAL COMMAND (/cmd AND .cmd) WITH THROTTLE & ANON VERIFY ─────────────────────────
def dual_command(
    app: Application,
    name: str | list[str],
    callback: Callable,
    *,
    group: int = 0,
    group_only: bool = False,
    anon_verify: bool = False,
    anon_right: str | None = None,
    anon_owner: bool = False,
):
    """Register both /<cmd> and .<cmd> handlers with per-user anti-flood throttling
    and automatic Rich Panel Anonymous Admin verification when enabled."""
    names = [name] if isinstance(name, str) else list(name)
    needs_anon_verify = bool(anon_verify or anon_right or anon_owner)

    async def _wrapped(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if needs_anon_verify and is_anon_admin(update):
            from modules.anonverify import request_anon_verification

            await request_anon_verification(
                update,
                ctx,
                callback=callback,
                required_right=anon_right,
                owner_only=anon_owner,
            )
            return

        user = update.effective_user
        if user and not is_bot_owner(user.id) and not is_dev(user.id):
            if not CMD_THROTTLE.allow(user.id):
                return
        await callback(update, ctx)

    cmd_filter = filters.ChatType.GROUPS if group_only else None
    app.add_handler(CommandHandler(names, _wrapped, filters=cmd_filter), group=group)

    joined = "|".join(re.escape(n) for n in names)
    dot_re = re.compile(rf"^\.(?:{joined})(?:@[A-Za-z0-9_]+)?(?:\s+(.*))?$", re.IGNORECASE | re.DOTALL)

    async def _dot_wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if not msg or not msg.text:
            return
        m = dot_re.match(msg.text.strip())
        if not m:
            return
        head = msg.text.strip().split()[0]
        if "@" in head:
            target_bot = head.split("@", 1)[1].lower()
            me = ctx.application.bot_data.get("me")
            if me and me.username and target_bot != me.username.lower():
                return
        rest = (m.group(1) or "").strip()
        ctx.args = rest.split() if rest else []
        await _wrapped(update, ctx)

    msg_filter = filters.TEXT & filters.Regex(dot_re) & filters.UpdateType.MESSAGE
    if group_only:
        msg_filter = msg_filter & filters.ChatType.GROUPS
    app.add_handler(MessageHandler(msg_filter, _dot_wrapper), group=group)


# ───────────────────────── TARGET RESOLUTION ─────────────────────────
@dataclass
class TargetUser:
    id: int
    first_name: str
    username: str | None = None


async def resolve_target(
    update: Update, ctx: ContextTypes.DEFAULT_TYPE
) -> tuple[TargetUser | None, list[str]]:
    """Resolve target user from reply, user ID, or @username."""
    msg = update.effective_message
    args = list(ctx.args or [])

    if msg and msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return TargetUser(id=u.id, first_name=u.first_name or str(u.id), username=u.username), args

    # Support clickable text_mention entities (users without @username)
    if msg and msg.entities:
        for ent in msg.entities:
            if ent.type == "text_mention" and ent.user:
                u = ent.user
                return TargetUser(id=u.id, first_name=u.first_name or str(u.id), username=u.username), args[1:]

    if not args:
        return None, []

    raw = args[0].strip()
    extra = args[1:]

    if raw.lstrip("-").isdigit():
        uid = int(raw)
        doc = await dbase.get_user(uid)
        if doc:
            return TargetUser(
                id=uid,
                first_name=doc.get("first_name") or str(uid),
                username=doc.get("username"),
            ), extra
        chat = update.effective_chat
        if chat:
            try:
                cm = await ctx.bot.get_chat_member(chat.id, uid)
                return TargetUser(
                    id=cm.user.id,
                    first_name=cm.user.first_name or str(uid),
                    username=cm.user.username,
                ), extra
            except TelegramError:
                pass
        return TargetUser(id=uid, first_name=str(uid), username=None), extra

    if raw.startswith("@") and len(raw) > 1:
        uname = raw[1:]
        doc = await dbase.find_user_by_username(uname)
        if doc:
            return TargetUser(
                id=int(doc["user_id"]),
                first_name=doc.get("first_name") or raw,
                username=doc.get("username"),
            ), extra
        # Fallback: scan group administrators if the @username isn't in local MongoDB yet
        chat = update.effective_chat
        if chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            try:
                admins = await ctx.bot.get_chat_administrators(chat.id)
                for a in admins:
                    if a.user.username and a.user.username.lower() == uname.lower():
                        return TargetUser(
                            id=a.user.id,
                            first_name=a.user.first_name or raw,
                            username=a.user.username,
                        ), extra
            except TelegramError:
                pass
        try:
            c = await ctx.bot.get_chat(raw)
            return TargetUser(
                id=c.id,
                first_name=c.first_name or c.title or raw,
                username=c.username,
            ), extra
        except TelegramError:
            return None, extra

    return None, extra


# ───────────────────────── CACHED PERMISSION HELPERS ─────────────────────────
_MEMBER_CACHE = TTLCache(maxsize=25000, ttl=30.0)


def is_bot_owner(user_id: int) -> bool:
    return user_id in config.OWNERS or user_id == config.BOT_OWNER_ID


def is_dev(user_id: int) -> bool:
    return user_id in config.DEVS or user_id == config.BOT_OWNER_ID


def is_anon_admin(update: Update) -> bool:
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat:
        return False
    return bool(msg.sender_chat and msg.sender_chat.id == chat.id)


def anon_guard(fn: Callable, *, right: str | None = None, owner_only: bool = False) -> Callable:
    """Wrap a non-dual_command handler so anonymous admins get Rich Panel verification."""
    @wraps(fn)
    async def _wrapped(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if is_anon_admin(update):
            from modules.anonverify import request_anon_verification

            await request_anon_verification(
                update,
                ctx,
                callback=fn,
                required_right=right,
                owner_only=owner_only,
            )
            return
        return await fn(update, ctx)
    return _wrapped


async def get_member(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, fresh: bool = False):
    key = (chat_id, user_id)
    if not fresh:
        hit, val = _MEMBER_CACHE.get_with_hit(key)
        if hit:
            return val
    try:
        m = await ctx.bot.get_chat_member(chat_id, user_id)
        _MEMBER_CACHE.set(key, m)
        return m
    except TelegramError:
        return None


def rights_of(member) -> dict[str, bool]:
    is_owner = bool(member and member.status == ChatMemberStatus.OWNER)
    is_admin = bool(member and member.status == ChatMemberStatus.ADMINISTRATOR)
    return {
        "is_owner": is_owner,
        "is_admin": is_owner or is_admin,
        "delete_messages": is_owner or (is_admin and bool(getattr(member, "can_delete_messages", False))),
        "restrict_members": is_owner or (is_admin and bool(getattr(member, "can_restrict_members", False))),
        "change_info": is_owner or (is_admin and bool(getattr(member, "can_change_info", False))),
        "invite_users": is_owner or (is_admin and bool(getattr(member, "can_invite_users", False))),
        "pin_messages": is_owner or (is_admin and bool(getattr(member, "can_pin_messages", False))),
        "promote_members": is_owner or (is_admin and bool(getattr(member, "can_promote_members", False))),
        "manage_video_chats": is_owner or (is_admin and bool(getattr(member, "can_manage_video_chats", False))),
    }


def member_has(member, *rights: str) -> bool:
    """Return True if member is owner or an admin possessing ALL specified `rights`."""
    if not rights:
        return bool(rights_of(member).get("is_admin", False))
    r = rights_of(member)
    return all(bool(r.get(right, False)) for right in rights)


async def require_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE, right: str | None = None) -> bool:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return False
    if is_anon_admin(update):
        return True
    if not user:
        return False
    if is_bot_owner(user.id):
        return True
    m = await get_member(ctx, chat.id, user.id)
    r = rights_of(m)
    if not r["is_admin"]:
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins can use this command.</blockquote>"), reply_to=msg.message_id)
        return False
    if right and not r.get(right, False):
        pretty = right.replace("_", " ").title()
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>⚠️ You need the <b>{pretty}</b> admin right for this.</blockquote>"),
            reply_to=msg.message_id,
        )
        return False
    return True


async def tag_missing(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user,
    missing: list[str],
    reply_to: int | None = None,
) -> None:
    who = mention(user) if user else "Admin"
    rights_str = ", ".join(f"<b>{esc(x)}</b>" for x in missing)
    await say(
        ctx,
        chat_id,
        T(f"<blockquote>⚠️ {who}, please grant me the {rights_str} right(s) first.</blockquote>"),
        reply_to=reply_to,
    )


async def perm_report(ctx: ContextTypes.DEFAULT_TYPE, chat) -> str:
    bm = await get_member(ctx, chat.id, ctx.bot.id, fresh=True)
    r = rights_of(bm)
    items = [
        ("Delete Messages", r["delete_messages"]),
        ("Ban / Restrict Users", r["restrict_members"]),
        ("Change Group Info", r["change_info"]),
        ("Invite Users", r["invite_users"]),
        ("Pin Messages", r["pin_messages"]),
        ("Add New Admins", r["promote_members"]),
        ("Manage Video Chats", r["manage_video_chats"]),
    ]
    lines = [f"<b>🛡 Bot Permissions — {esc(chat.title or str(chat.id))}</b>\n"]
    for label, ok in items:
        lines.append(f"• {'✅' if ok else '❌'} {label}")
    return T("<blockquote>" + "\n".join(lines) + "</blockquote>")


async def is_group_owner(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    m = await get_member(ctx, chat_id, user_id)
    return bool(m and m.status == ChatMemberStatus.OWNER)


async def is_group_admin(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    m = await get_member(ctx, chat_id, user_id)
    return bool(m and m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR))


async def is_full_admin(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if is_bot_owner(user_id):
        return True
    m = await get_member(ctx, chat_id, user_id)
    return rights_of(m)["delete_messages"]


async def get_real_group_owner_id(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> int | None:
    try:
        admins = await ctx.bot.get_chat_administrators(chat_id)
        for admin in admins:
            if admin.status == ChatMemberStatus.OWNER:
                return admin.user.id
    except TelegramError as e:
        log.warning("failed to get owner id for %s: %s", chat_id, e)
    return None
