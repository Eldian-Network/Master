"""Unified Native Bot API 10.x Rich Message Panel Engine for python-telegram-bot (PTB).

Renders every panel across the bot as a native Bot API 10.x Rich Message Card
(Eldian Links / Maki-style pill buttons INSIDE the message bubble, real hairline
dividers, blockquotes, and footer) via `send_rich_message` & `edit_message_text`:
  * Validated block types: `blockquote`, `paragraph`, `divider`, `buttons`, `footer`
  * Adapts automatically if optional fields (`icon_custom_emoji_id`, `footer`,
    `message_effect_id`) are rejected on a given chat/server without abandoning
    native Rich Messages.
  * Automatically converts raw dict API responses back into `telegram.Message`
    objects so callers reading `.message_id`, `.chat_id`, or calling `.delete()`
    work seamlessly.
  * Falls back cleanly to identical styled HTML + coloured InlineKeyboardMarkup
    only if a server does not support `send_rich_message`.
"""
from __future__ import annotations

import html as _html
import logging
import re
import time
import warnings
from dataclasses import dataclass, field
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import ContextTypes
from telegram.warnings import PTBUserWarning

warnings.filterwarnings(
    "ignore",
    message=r".*Bot\.edit_message_text.*",
    category=PTBUserWarning,
)

import config
from common import B, F, T, pe, private_effect_kwargs, strip_custom_emojis

log = logging.getLogger("rich_panel")

_fails: int = 0
_MAX_FAILS: int = 3
_rich_icons_ok: bool = True
_rich_footer_ok: bool = True
_rich_custom_emoji_ok: bool = True
_DIVIDER_LINE: str = "━━━━━━━━━━━━━━━━━━━━"

_CODE_RE = re.compile(r"<(?:code|pre)\b[^>]*>(.*?)</(?:code|pre)>", re.DOTALL | re.IGNORECASE)
_TG_EMOJI_RE = re.compile(r'<tg-emoji\s+emoji-id=["\']([^"\']+)["\']>(.*?)</tg-emoji>', re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_PRESERVE_TOKEN_RE = re.compile(r"(\x00(?:CODE|CE)\d+\x00|https?://\S+|tg://\S+|@[A-Za-z0-9_]{3,})")
_PREMIUM_EMOJI_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(config.PREMIUM_EMOJIS.keys(), key=len, reverse=True))
)


def rich_api_enabled() -> bool:
    return bool(config.RICH_PANELS and _fails < _MAX_FAILS)


def reset_rich_failures() -> None:
    global _fails, _rich_icons_ok, _rich_footer_ok, _rich_custom_emoji_ok
    _fails = 0
    _rich_icons_ok = True
    _rich_footer_ok = True
    _rich_custom_emoji_ok = True


def _html_to_rich_text(
    text: str,
    *,
    fancy: bool = True,
    use_custom_emojis: bool = True,
    prefix_emoji_id: str | None = None,
    prefix_fallback: str = "",
) -> str | list[Any]:
    """Convert HTML-formatted panel prose into Bot API 10.x `InputRichText` (str or list with custom_emoji)."""
    raw = str(text or "")
    ce_stash: list[tuple[str, str]] = []

    def _stash_tg_emoji(m: re.Match) -> str:
        eid, fb = m.group(1).strip(), _html.unescape(_HTML_TAG_RE.sub("", m.group(2))) or "✨"
        idx = len(ce_stash)
        ce_stash.append((eid, fb))
        return f"\x00CE{idx}\x00"

    raw = _TG_EMOJI_RE.sub(_stash_tg_emoji, raw)

    # Stash <code> / <pre> inner text so it stays un-fancified
    code_stash: list[str] = []

    def _stash_code(m: re.Match) -> str:
        inner = _html.unescape(_HTML_TAG_RE.sub("", m.group(1)))
        idx = len(code_stash)
        code_stash.append(inner)
        return f"\x00CODE{idx}\x00"

    raw = _CODE_RE.sub(_stash_code, raw)

    # Strip remaining HTML tags and unescape entities
    plain = _html.unescape(_HTML_TAG_RE.sub("", raw))

    # Upgrade any remaining standard emojis from config.PREMIUM_EMOJIS into custom emoji tokens
    def _stash_std_emoji(m: re.Match) -> str:
        em = m.group(0)
        idx = len(ce_stash)
        ce_stash.append((config.PREMIUM_EMOJIS[em], em))
        return f"\x00CE{idx}\x00"

    plain = _PREMIUM_EMOJI_RE.sub(_stash_std_emoji, plain)

    if fancy and config.RICH_FANCY:
        parts = _PRESERVE_TOKEN_RE.split(plain)
        out: list[str] = []
        for idx, part in enumerate(parts):
            if not part:
                continue
            if idx % 2 == 1:
                out.append(part)
            else:
                out.append(F(part))
        plain = "".join(out)

    # Restore code spans
    for idx, val in enumerate(code_stash):
        plain = plain.replace(f"\x00CODE{idx}\x00", val)
    plain = plain.strip()

    # Prepend optional QuoteBlock custom emoji
    if prefix_emoji_id:
        idx = len(ce_stash)
        ce_stash.append((str(prefix_emoji_id), prefix_fallback or "✨"))
        plain = f"\x00CE{idx}\x00 " + plain
    elif prefix_fallback:
        if prefix_fallback in config.PREMIUM_EMOJIS:
            idx = len(ce_stash)
            ce_stash.append((config.PREMIUM_EMOJIS[prefix_fallback], prefix_fallback))
            plain = f"\x00CE{idx}\x00 " + plain
        else:
            plain = f"{prefix_fallback} " + plain

    if not use_custom_emojis or not ce_stash:
        for idx, (_eid, fb) in enumerate(ce_stash):
            plain = plain.replace(f"\x00CE{idx}\x00", fb)
        return plain

    # Split into Bot API 10.x InputRichText list with native `custom_emoji` objects
    segments: list[Any] = []
    ce_token_re = re.compile(r"\x00CE(\d+)\x00")
    pos = 0
    for m in ce_token_re.finditer(plain):
        if m.start() > pos:
            segments.append(plain[pos : m.start()])
        eid, fb = ce_stash[int(m.group(1))]
        segments.append(
            {
                "type": "custom_emoji",
                "custom_emoji_id": eid,
                "alternative_text": fb,
            }
        )
        pos = m.end()
    if pos < len(plain):
        segments.append(plain[pos:])

    if not segments:
        return ""
    if len(segments) == 1 and isinstance(segments[0], str):
        return segments[0]
    return segments


# ───────────────────────── BLOCK DEFINITIONS ─────────────────────────
@dataclass
class PanelButton:
    label: str
    callback_data: str | None = None
    url: str | None = None
    style: str = "primary"   # "primary" | "success" | "danger"
    icon: str | None = None
    fancy: bool = True

    def to_ptb_button(self) -> InlineKeyboardButton:
        return B(
            self.label,
            self.callback_data,
            url=self.url,
            style=self.style,
            icon=self.icon,
            fancy=self.fancy,
        )

    def to_rich_dict(
        self,
        *,
        include_icon: bool = True,
        drop_tg_user_urls: bool = True,
    ) -> dict[str, Any]:
        d: dict[str, Any] = {
            "text": F(self.label) if self.fancy else self.label,
            "style": self.style,
        }
        url = self.url
        cb = self.callback_data
        if drop_tg_user_urls and url and str(url).lower().startswith("tg://"):
            url = None
            cb = cb or "ui:owner"
        if cb is not None:
            d["callback_data"] = cb
        elif url is not None:
            d["url"] = url
        else:
            d["callback_data"] = "noop"
        if include_icon and self.icon:
            d["icon_custom_emoji_id"] = str(self.icon)
        return d


@dataclass
class QuoteBlock:
    text: str
    emoji_id: str | None = None
    fallback_emoji: str = ""
    fancy: bool = True


@dataclass
class ExpandableQuoteBlock:
    text: str
    fancy: bool = True


@dataclass
class ParagraphBlock:
    text: str
    fancy: bool = True


@dataclass
class DividerBlock:
    pass


@dataclass
class ButtonRow:
    buttons: list[PanelButton] = field(default_factory=list)


@dataclass
class FooterBlock:
    text: str
    fancy: bool = True


@dataclass
class RichPanel:
    blocks: list[Any] = field(default_factory=list)

    def to_rich_payload(
        self,
        *,
        include_icons: bool | None = None,
        include_footer: bool | None = None,
        include_custom_emojis: bool | None = None,
        drop_tg_user_urls: bool = True,
    ) -> dict[str, Any]:
        """Serialize to native Bot API 10.x `rich_message` JSON schema."""
        use_icons = _rich_icons_ok if include_icons is None else include_icons
        use_footer = _rich_footer_ok if include_footer is None else include_footer
        use_ce = _rich_custom_emoji_ok if include_custom_emojis is None else include_custom_emojis
        rich_blocks: list[dict[str, Any]] = []

        for blk in self.blocks:
            if isinstance(blk, QuoteBlock):
                txt = _html_to_rich_text(
                    blk.text,
                    fancy=blk.fancy,
                    use_custom_emojis=use_ce,
                    prefix_emoji_id=blk.emoji_id,
                    prefix_fallback=blk.fallback_emoji,
                )
                if txt:
                    rich_blocks.append(
                        {
                            "type": "blockquote",
                            "blocks": [{"type": "paragraph", "text": txt}],
                        }
                    )
            elif isinstance(blk, ExpandableQuoteBlock):
                txt = _html_to_rich_text(blk.text, fancy=blk.fancy, use_custom_emojis=use_ce)
                if txt:
                    rich_blocks.append(
                        {
                            "type": "blockquote",
                            "blocks": [{"type": "paragraph", "text": txt}],
                        }
                    )
            elif isinstance(blk, ParagraphBlock):
                txt = _html_to_rich_text(blk.text, fancy=blk.fancy, use_custom_emojis=use_ce)
                if txt:
                    rich_blocks.append({"type": "paragraph", "text": txt})
            elif isinstance(blk, DividerBlock):
                if rich_blocks and rich_blocks[-1].get("type") != "divider":
                    rich_blocks.append({"type": "divider"})
            elif isinstance(blk, ButtonRow):
                btns = [
                    b.to_rich_dict(include_icon=use_icons, drop_tg_user_urls=drop_tg_user_urls)
                    for b in blk.buttons
                ]
                if btns:
                    rich_blocks.append({"type": "buttons", "buttons": btns})
            elif isinstance(blk, FooterBlock):
                # Keep footer text plain str (some Bot API servers require footer.text to be str)
                txt = _html_to_rich_text(blk.text, fancy=blk.fancy, use_custom_emojis=False)
                if txt:
                    if use_footer:
                        rich_blocks.append({"type": "footer", "text": txt})
                    else:
                        rich_blocks.append({"type": "paragraph", "text": txt})

        while rich_blocks and rich_blocks[-1].get("type") == "divider":
            rich_blocks.pop()
        return {"blocks": rich_blocks or [{"type": "paragraph", "text": F("Panel")}]}

    def to_html_and_markup(self) -> tuple[str, InlineKeyboardMarkup | None]:
        """Render the same panel as styled HTML + coloured InlineKeyboardMarkup (fallback)."""
        html_parts: list[str] = []
        kb_rows: list[list[InlineKeyboardButton]] = []

        for blk in self.blocks:
            if isinstance(blk, QuoteBlock):
                prefix = ""
                if blk.emoji_id:
                    prefix = pe(blk.emoji_id, blk.fallback_emoji or "🛡") + " "
                elif blk.fallback_emoji:
                    prefix = f"{blk.fallback_emoji} "
                body = T(blk.text) if blk.fancy else str(blk.text)
                html_parts.append(f"<blockquote>{prefix}{body}</blockquote>")
            elif isinstance(blk, ExpandableQuoteBlock):
                body = T(blk.text) if blk.fancy else str(blk.text)
                html_parts.append(f"<blockquote expandable>{body}</blockquote>")
            elif isinstance(blk, ParagraphBlock):
                html_parts.append(T(blk.text) if blk.fancy else str(blk.text))
            elif isinstance(blk, DividerBlock):
                html_parts.append(f"<code>{_DIVIDER_LINE}</code>")
            elif isinstance(blk, ButtonRow):
                row_btns = [b.to_ptb_button() for b in blk.buttons]
                if row_btns:
                    kb_rows.append(row_btns)
            elif isinstance(blk, FooterBlock):
                body = T(blk.text) if blk.fancy else str(blk.text)
                html_parts.append(f"<i>{body}</i>")

        cleaned: list[str] = []
        for part in html_parts:
            if part == f"<code>{_DIVIDER_LINE}</code>" and (
                not cleaned or cleaned[-1] == f"<code>{_DIVIDER_LINE}</code>"
            ):
                continue
            cleaned.append(part)
        if cleaned and cleaned[-1] == f"<code>{_DIVIDER_LINE}</code>":
            cleaned.pop()

        text = "\n\n".join(cleaned) or F("Panel")
        markup = InlineKeyboardMarkup(kb_rows) if kb_rows else None
        return text, markup


# ───────────────────────── SHORTCUT CONSTRUCTORS ─────────────────────────
def btn(
    label: str,
    cb: str | None = None,
    *,
    url: str | None = None,
    style: str = "primary",
    icon: str | None = None,
    fancy: bool = True,
) -> PanelButton:
    return PanelButton(label=label, callback_data=cb, url=url, style=style, icon=icon, fancy=fancy)


def row(*buttons: PanelButton) -> ButtonRow:
    return ButtonRow(buttons=list(buttons))


def quote(
    text: str,
    emoji_id: str | None = None,
    fallback: str = "",
    *,
    fancy: bool = True,
) -> QuoteBlock:
    return QuoteBlock(text=text, emoji_id=emoji_id, fallback_emoji=fallback, fancy=fancy)


def expandable_quote(text: str, *, fancy: bool = True) -> ExpandableQuoteBlock:
    return ExpandableQuoteBlock(text=text, fancy=fancy)


def para(text: str, *, fancy: bool = True) -> ParagraphBlock:
    return ParagraphBlock(text=text, fancy=fancy)


def divider() -> DividerBlock:
    return DividerBlock()


def footer(text: str | None = None, *, fancy: bool = True) -> FooterBlock:
    return FooterBlock(text=text or f"⚡ {config.FOOTER_TEXT}", fancy=fancy)


def nav_blocks(
    back_cb: str = "ui:home",
    close_cb: str = "ui:close",
    *,
    prev_cb: str | None = None,
    next_cb: str | None = None,
) -> list[Any]:
    """Standard panel navigation rows using the configured premium emoji IDs."""
    blocks: list[Any] = [divider()]
    if prev_cb or next_cb:
        pager: list[PanelButton] = []
        if prev_cb:
            pager.append(btn("Prev", prev_cb, style="primary", icon=config.NAV_PREV_EMOJI_ID))
        if next_cb:
            pager.append(btn("Next", next_cb, style="primary", icon=config.NAV_NEXT_EMOJI_ID))
        blocks.append(ButtonRow(buttons=pager))
    blocks.append(
        row(
            btn("Back", back_cb, style="primary", icon=config.NAV_BACK_EMOJI_ID),
            btn("Close", close_cb, style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
        )
    )
    return blocks


# ───────────────────────── MESSAGE DESERIALIZER & MARKUP SANITIZER ─────────────────────────
def _to_message(raw: Any, bot) -> Any:
    """Convert raw dict from `do_api_request` into a PTB `Message` when possible."""
    if isinstance(raw, Message):
        return raw
    if isinstance(raw, dict):
        try:
            msg = Message.de_json(raw, bot)
            if msg is not None:
                return msg
        except Exception:
            pass
    return raw


def _sanitize_markup(
    markup: InlineKeyboardMarkup | None,
    *,
    strip_icons: bool = False,
    plain_only: bool = False,
    drop_tg_user_urls: bool = False,
) -> InlineKeyboardMarkup | None:
    """Build a safe fallback InlineKeyboardMarkup without failing on tg://user?id= or custom emoji icons."""
    if not isinstance(markup, InlineKeyboardMarkup):
        return markup
    rows = []
    for r in markup.inline_keyboard:
        new_row = []
        for b in r:
            d = b.to_dict()
            text = d.get("text", "")
            cb = d.get("callback_data")
            url = d.get("url")
            if drop_tg_user_urls and url and str(url).lower().startswith("tg://"):
                url = None
                cb = cb or "ui:owner"
            if plain_only:
                if url:
                    new_row.append(InlineKeyboardButton(text=text, url=url))
                elif cb:
                    new_row.append(InlineKeyboardButton(text=text, callback_data=cb))
            else:
                style = d.get("style")
                icon = None if strip_icons else d.get("icon_custom_emoji_id")
                new_row.append(B(text, cb, url=url, style=style, icon=icon, fancy=False))
        if new_row:
            rows.append(new_row)
    return InlineKeyboardMarkup(rows) if rows else None


# ───────────────────────── NATIVE RICH MESSAGE SEND / EDIT ─────────────────────────
async def _try_send_rich_api(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    panel: RichPanel,
    reply_to: int | None = None,
):
    """Send native Bot API 10.x Rich Message (`send_rich_message`) with adaptive capability fallback."""
    global _fails, _rich_icons_ok, _rich_footer_ok, _rich_custom_emoji_ok
    if not rich_api_enabled():
        return None

    use_icons = _rich_icons_ok
    use_footer = _rich_footer_ok
    use_ce = _rich_custom_emoji_ok
    eff = private_effect_kwargs(chat_id)
    reply_param = (
        {"message_id": reply_to, "allow_sending_without_reply": True}
        if reply_to
        else None
    )

    for _attempt in range(5):
        kw: dict[str, Any] = {
            "chat_id": chat_id,
            "rich_message": panel.to_rich_payload(
                include_icons=use_icons,
                include_footer=use_footer,
                include_custom_emojis=use_ce,
            ),
            **eff,
        }
        if reply_param:
            kw["reply_parameters"] = reply_param
        try:
            raw = await ctx.bot.do_api_request("send_rich_message", api_kwargs=kw)
            _fails = 0
            return _to_message(raw, ctx.bot)
        except BadRequest as e:
            err = str(e).lower()
            if "effect" in err and eff:
                eff = {}
                continue
            if "reply" in err and reply_param:
                reply_param = None
                continue
            if "footer" in err and use_footer:
                use_footer = False
                _rich_footer_ok = False
                log.info("Rich message footer block unsupported — rendering footer as paragraph")
                continue
            if "custom_emoji" in err and use_ce:
                use_ce = False
                _rich_custom_emoji_ok = False
                log.info("Rich message custom_emoji unsupported — retrying with fallback emojis")
                continue
            if any(k in err for k in ("icon_custom_emoji", "emoji", "button")) and use_icons:
                use_icons = False
                _rich_icons_ok = False
                log.info("Rich message button custom emojis unsupported — retrying native rich buttons")
                continue
            if any(k in err for k in ("not enough rights", "chat not found", "user is deactivated", "have no rights")):
                raise
            _fails += 1
            log.warning("send_rich_message failed (%s) [%d/%d] — falling back to HTML panel", e, _fails, _MAX_FAILS)
            return None
        except RetryAfter:
            # Never fall back to a second send_message call when Telegram says RetryAfter
            raise
        except Exception as e:
            _fails += 1
            log.debug("send_rich_message error (%s: %s) [%d/%d]", type(e).__name__, e, _fails, _MAX_FAILS)
            return None
    return None


# Per-chat editMessageText flood-wait circuit breaker (chat_id -> monotonic resume timestamp)
_EDIT_COOLDOWN: dict[int, float] = {}


def _retry_secs(err: RetryAfter) -> float:
    ra = err.retry_after
    return float(ra.total_seconds()) if hasattr(ra, "total_seconds") else float(ra)


def _mark_edit_cooldown(chat_id: int, err: RetryAfter, source: str) -> None:
    secs = _retry_secs(err)
    _EDIT_COOLDOWN[chat_id] = max(_EDIT_COOLDOWN.get(chat_id, 0.0), time.monotonic() + secs + 2.0)
    if len(_EDIT_COOLDOWN) > 5000:
        now = time.monotonic()
        for k in [cid for cid, until in _EDIT_COOLDOWN.items() if until <= now]:
            _EDIT_COOLDOWN.pop(k, None)
    log.warning("%s flood-wait on chat %s: pausing edits for %.0fs", source, chat_id, secs)


def _in_edit_cooldown(chat_id: int) -> bool:
    until = _EDIT_COOLDOWN.get(chat_id)
    if not until:
        return False
    if time.monotonic() < until:
        return True
    _EDIT_COOLDOWN.pop(chat_id, None)
    return False


async def _try_edit_rich_api(
    bot,
    chat_id: int,
    message_id: int,
    panel: RichPanel,
) -> bool:
    """Edit an existing message into a native Bot API 10.x Rich Message."""
    global _rich_icons_ok, _rich_footer_ok, _rich_custom_emoji_ok
    if not rich_api_enabled():
        return False
    if _in_edit_cooldown(chat_id):
        raise RetryAfter(max(1, int(_EDIT_COOLDOWN.get(chat_id, 0.0) - time.monotonic())))

    use_icons = _rich_icons_ok
    use_footer = _rich_footer_ok
    use_ce = _rich_custom_emoji_ok

    for _attempt in range(4):
        kw: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "rich_message": panel.to_rich_payload(
                include_icons=use_icons,
                include_footer=use_footer,
                include_custom_emojis=use_ce,
            ),
        }
        try:
            await bot.do_api_request("edit_message_text", api_kwargs=kw)
            return True
        except RetryAfter as e:
            _mark_edit_cooldown(chat_id, e, "edit_rich_api")
            raise
        except BadRequest as e:
            err = str(e).lower()
            if "message is not modified" in err or "not modified" in err:
                return True
            if "footer" in err and use_footer:
                use_footer = False
                _rich_footer_ok = False
                continue
            if "custom_emoji" in err and use_ce:
                use_ce = False
                _rich_custom_emoji_ok = False
                continue
            if any(k in err for k in ("icon_custom_emoji", "emoji", "button")) and use_icons:
                use_icons = False
                _rich_icons_ok = False
                continue
            log.debug("edit_message_text rich_message failed (%s) — falling back to HTML edit", e)
            return False
        except Exception as e:
            log.debug("edit_message_text rich_message error (%s)", e)
            return False
    return False


async def send_panel(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    panel: RichPanel,
    *,
    reply_to: int | None = None,
    disable_web_page_preview: bool = True,
):
    """Send a RichPanel (native Bot API 10.x Rich Message first, HTML + coloured buttons fallback)."""
    rich_res = await _try_send_rich_api(ctx, chat_id, panel, reply_to=reply_to)
    if rich_res is not None:
        return rich_res

    html_text, markup = panel.to_html_and_markup()
    kwargs: dict[str, Any] = {
        "parse_mode": ParseMode.HTML,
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
        return await ctx.bot.send_message(chat_id, html_text, **kwargs)
    except BadRequest as e:
        err = str(e).lower()
        log.warning("send_panel HTML attempt failed (%s), retrying with fallbacks", e)

        if "effect" in err and "message_effect_id" in kwargs:
            kwargs.pop("message_effect_id", None)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        if "reply" in err and "reply_parameters" in kwargs:
            kwargs.pop("reply_parameters", None)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        if ("button_user" in err or "button_url" in err) and markup is not None:
            kwargs["reply_markup"] = _sanitize_markup(markup, drop_tg_user_urls=True)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        if any(k in err for k in ("emoji", "icon_custom_emoji", "style", "button", "document", "entity", "parse")):
            cleaned = strip_custom_emojis(html_text)
            kwargs.pop("message_effect_id", None)
            if markup is not None:
                kwargs["reply_markup"] = _sanitize_markup(
                    markup, strip_icons=True, drop_tg_user_urls=True
                )
            try:
                return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
            except BadRequest:
                if markup is not None:
                    kwargs["reply_markup"] = _sanitize_markup(
                        markup, plain_only=True, drop_tg_user_urls=True
                    )
                try:
                    return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
                except BadRequest:
                    kwargs.pop("reply_markup", None)
                    return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
        raise


async def edit_message_panel(
    bot,
    chat_id: int,
    message_id: int,
    panel: RichPanel,
    *,
    disable_web_page_preview: bool = True,
) -> bool:
    """Edit any message by (chat_id, message_id) into a RichPanel (native Rich API first)."""
    if _in_edit_cooldown(chat_id):
        return False
    try:
        if await _try_edit_rich_api(bot, chat_id, message_id, panel):
            return True
    except RetryAfter:
        return False

    html_text, markup = panel.to_html_and_markup()
    try:
        await bot.edit_message_text(
            chat_id=chat_id,
            message_id=message_id,
            text=html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except RetryAfter as e:
        _mark_edit_cooldown(chat_id, e, "edit_message_panel")
        return False
    except BadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err or "not modified" in err:
            return True
        if any(k in err for k in ("emoji", "icon_custom_emoji", "style", "button", "entity", "parse")):
            cleaned = strip_custom_emojis(html_text)
            stripped_kb = _sanitize_markup(markup, strip_icons=True, drop_tg_user_urls=True)
            try:
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=cleaned,
                    parse_mode=ParseMode.HTML,
                    reply_markup=stripped_kb,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
            except BadRequest:
                plain_kb = _sanitize_markup(markup, plain_only=True, drop_tg_user_urls=True)
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=cleaned,
                    parse_mode=ParseMode.HTML,
                    reply_markup=plain_kb,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
        raise
    except TelegramError as e:
        log.warning("edit_message_panel error: %s", e)
        return False


async def edit_panel(
    query,
    panel: RichPanel,
    *,
    disable_web_page_preview: bool = True,
) -> bool:
    """Edit an existing callback query message into a new RichPanel (native Rich API first)."""
    msg = getattr(query, "message", None)
    chat_id = getattr(msg, "chat_id", None) if msg is not None else None
    if chat_id is not None and _in_edit_cooldown(chat_id):
        return False

    bot = getattr(query, "get_bot", lambda: None)() if hasattr(query, "get_bot") else None
    if msg is not None and bot is not None:
        try:
            if await _try_edit_rich_api(bot, msg.chat_id, msg.message_id, panel):
                return True
        except RetryAfter:
            return False

    html_text, markup = panel.to_html_and_markup()
    try:
        await query.edit_message_text(
            html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
    except RetryAfter as e:
        if chat_id is not None:
            _mark_edit_cooldown(chat_id, e, "edit_panel")
        return False
    except BadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err:
            return True
        if any(k in err for k in ("emoji", "icon_custom_emoji", "style", "button", "entity", "parse")):
            cleaned = strip_custom_emojis(html_text)
            stripped_kb = _sanitize_markup(markup, strip_icons=True, drop_tg_user_urls=True)
            try:
                await query.edit_message_text(
                    cleaned,
                    parse_mode=ParseMode.HTML,
                    reply_markup=stripped_kb,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
            except BadRequest:
                plain_kb = _sanitize_markup(markup, plain_only=True, drop_tg_user_urls=True)
                await query.edit_message_text(
                    cleaned,
                    parse_mode=ParseMode.HTML,
                    reply_markup=plain_kb,
                    disable_web_page_preview=disable_web_page_preview,
                )
                return True
        raise
    except TelegramError as e:
        log.warning("edit_panel error: %s", e)
        return False


def quick_panel(
    header: str,
    body: str = "",
    *,
    buttons: list[ButtonRow] | None = None,
    emoji_id: str | None = None,
    fallback_emoji: str = "",
    include_footer: bool = False,
) -> RichPanel:
    """Convenience builder for concise status/action cards using native rich_panel layout."""
    blocks: list[Any] = [quote(header, emoji_id=emoji_id, fallback=fallback_emoji)]
    if body:
        blocks.append(para(body))
    if buttons:
        blocks.append(divider())
        blocks.extend(buttons)
    if include_footer:
        blocks.append(divider())
        blocks.append(footer())
    return RichPanel(blocks=blocks)
