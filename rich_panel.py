"""Unified Rich Message Panel engine for python-telegram-bot (PTB).

Mirrors the Bot API 10.x rich_panel.py block layout (quote header, expandable
quote sections, divider lines, 2-column coloured button rows with custom emoji
icons, footer, bold-italic font schema):
  * Attempts Bot API rich message format first when RICH_PANELS=1 and failures < 3.
  * Automatically falls back to an identical styled HTML Rich Card + coloured
    InlineKeyboardMarkup (with style="primary"|"success"|"danger" and
    icon_custom_emoji_id) so EVERY button & panel works seamlessly across all
    Telegram clients and PTB versions.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

import config
from common import B, F, T, pe, private_effect_kwargs, strip_button_icons, strip_custom_emojis

log = logging.getLogger("rich_panel")

_fails: int = 0
_MAX_FAILS: int = 3
_DIVIDER_LINE: str = "━━━━━━━━━━━━━━━━━━━━"


def rich_api_enabled() -> bool:
    # Styled HTML + coloured InlineKeyboardButton (style + icon_custom_emoji_id) renders natively
    # across all Telegram clients; only send raw sendRichMessage blocks if explicitly opted in.
    return bool(config.RICH_PANELS and os.getenv("RICH_API_BLOCKS", "0") == "1" and _fails < _MAX_FAILS)


def reset_rich_failures() -> None:
    global _fails
    _fails = 0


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

    def to_rich_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "text": F(self.label) if self.fancy else self.label,
            "style": self.style,
        }
        if self.callback_data is not None:
            d["callback_data"] = self.callback_data
        elif self.url is not None:
            d["url"] = self.url
        if self.icon:
            d["icon_custom_emoji_id"] = str(self.icon)
        return d


@dataclass
class QuoteBlock:
    text: str
    emoji_id: str | None = None
    fallback_emoji: str = ""


@dataclass
class ExpandableQuoteBlock:
    text: str


@dataclass
class ParagraphBlock:
    text: str


@dataclass
class DividerBlock:
    pass


@dataclass
class ButtonRow:
    buttons: list[PanelButton] = field(default_factory=list)


@dataclass
class FooterBlock:
    text: str


@dataclass
class RichPanel:
    blocks: list[Any] = field(default_factory=list)

    def to_rich_payload(self) -> dict[str, Any]:
        """Serialize to Bot API 10.x rich_message JSON schema."""
        rich_blocks: list[dict[str, Any]] = []
        for blk in self.blocks:
            if isinstance(blk, QuoteBlock):
                prefix = f"{blk.fallback_emoji} " if blk.fallback_emoji else ""
                rich_blocks.append(
                    {
                        "type": "blockquote",
                        "blocks": [{"type": "paragraph", "text": strip_custom_emojis(prefix + blk.text)}],
                    }
                )
            elif isinstance(blk, ExpandableQuoteBlock):
                rich_blocks.append(
                    {
                        "type": "blockquote",
                        "blocks": [{"type": "paragraph", "text": strip_custom_emojis(blk.text)}],
                    }
                )
            elif isinstance(blk, ParagraphBlock):
                rich_blocks.append({"type": "paragraph", "text": strip_custom_emojis(blk.text)})
            elif isinstance(blk, DividerBlock):
                rich_blocks.append({"type": "divider"})
            elif isinstance(blk, ButtonRow):
                rich_blocks.append(
                    {"type": "buttons", "buttons": [b.to_rich_dict() for b in blk.buttons]}
                )
            elif isinstance(blk, FooterBlock):
                rich_blocks.append({"type": "footer", "text": strip_custom_emojis(blk.text)})
        return {"blocks": rich_blocks}

    def to_html_and_markup(self) -> tuple[str, InlineKeyboardMarkup | None]:
        """Render the exact same panel as styled HTML + coloured InlineKeyboardMarkup."""
        html_parts: list[str] = []
        kb_rows: list[list[InlineKeyboardButton]] = []

        for blk in self.blocks:
            if isinstance(blk, QuoteBlock):
                prefix = ""
                if blk.emoji_id:
                    prefix = pe(blk.emoji_id, blk.fallback_emoji or "🛡") + " "
                elif blk.fallback_emoji:
                    prefix = f"{blk.fallback_emoji} "
                html_parts.append(f"<blockquote>{prefix}{T(blk.text)}</blockquote>")
            elif isinstance(blk, ExpandableQuoteBlock):
                html_parts.append(f"<blockquote expandable>{T(blk.text)}</blockquote>")
            elif isinstance(blk, ParagraphBlock):
                html_parts.append(T(blk.text))
            elif isinstance(blk, DividerBlock):
                html_parts.append(f"<code>{_DIVIDER_LINE}</code>")
            elif isinstance(blk, ButtonRow):
                row = [b.to_ptb_button() for b in blk.buttons]
                if row:
                    kb_rows.append(row)
            elif isinstance(blk, FooterBlock):
                html_parts.append(f"<i>{T(blk.text)}</i>")

        # Remove consecutive dividers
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


def quote(text: str, emoji_id: str | None = None, fallback: str = "") -> QuoteBlock:
    return QuoteBlock(text=text, emoji_id=emoji_id, fallback_emoji=fallback)


def expandable_quote(text: str) -> ExpandableQuoteBlock:
    return ExpandableQuoteBlock(text=text)


def para(text: str) -> ParagraphBlock:
    return ParagraphBlock(text=text)


def divider() -> DividerBlock:
    return DividerBlock()


def footer(text: str | None = None) -> FooterBlock:
    return FooterBlock(text=text or f"⚡ {config.FOOTER_TEXT}")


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


# ───────────────────────── SEND / EDIT ENGINE ─────────────────────────
async def _try_send_rich_api(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    panel: RichPanel,
    reply_to: int | None = None,
):
    """Attempt native Bot API sendRichMessage if supported by the connected Bot API server."""
    global _fails
    if not rich_api_enabled():
        return None
    # Native sendRichMessage is only tried if the PTB Bot supports _post and endpoint exists
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "rich_message": panel.to_rich_payload(),
        **private_effect_kwargs(chat_id),
    }
    if reply_to:
        payload["reply_parameters"] = {
            "message_id": reply_to,
            "allow_sending_without_reply": True,
        }
    try:
        raw = await ctx.bot._post("sendRichMessage", payload)  # type: ignore[attr-defined]
        _fails = 0
        return raw
    except BadRequest as e:
        # Official Bot API returns 404/BadRequest for sendRichMessage -> disable immediately without wasting retries
        _fails = _MAX_FAILS
        log.info("Rich message API unsupported (%s) — using styled HTML panels", e)
        return None
    except Exception as e:
        _fails += 1
        if _fails <= _MAX_FAILS:
            log.debug(
                "Rich message API unavailable (%s: %s) [%d/%d] — using styled HTML panel",
                type(e).__name__,
                e,
                _fails,
                _MAX_FAILS,
            )
        return None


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


async def send_panel(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    panel: RichPanel,
    *,
    reply_to: int | None = None,
    disable_web_page_preview: bool = True,
):
    """Send a RichPanel (trying Bot API rich message first, then styled HTML + coloured buttons)."""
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
        log.warning("send_panel primary attempt failed (%s), retrying with fallbacks", e)

        # 1) Strip unsupported private message_effect_id
        if "effect" in err and "message_effect_id" in kwargs:
            kwargs.pop("message_effect_id", None)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        # 2) Strip broken reply_parameters if original message vanished
        if "reply" in err and "reply_parameters" in kwargs:
            kwargs.pop("reply_parameters", None)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        # 3) Sanitize tg://user?id= buttons (Button_user_invalid / Button_url_invalid)
        if ("button_user" in err or "button_url" in err) and markup is not None:
            kwargs["reply_markup"] = _sanitize_markup(markup, drop_tg_user_urls=True)
            try:
                return await ctx.bot.send_message(chat_id, html_text, **kwargs)
            except BadRequest as e2:
                e = e2
                err = str(e).lower()

        # 4) Strip custom emojis & button icons (keep coloured styles + safe URLs)
        if any(k in err for k in ("emoji", "icon_custom_emoji", "style", "button", "document", "entity", "parse")):
            cleaned = strip_custom_emojis(html_text)
            kwargs.pop("message_effect_id", None)
            if markup is not None:
                kwargs["reply_markup"] = _sanitize_markup(
                    markup, strip_icons=True, drop_tg_user_urls=True
                )
            try:
                return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
            except BadRequest as e3:
                log.warning("send_panel icon-stripped retry failed (%s), trying plain buttons", e3)
                if markup is not None:
                    kwargs["reply_markup"] = _sanitize_markup(
                        markup, plain_only=True, drop_tg_user_urls=True
                    )
                try:
                    return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
                except BadRequest as e4:
                    log.warning("send_panel plain-button retry failed (%s), sending text only", e4)
                    kwargs.pop("reply_markup", None)
                    return await ctx.bot.send_message(chat_id, cleaned, **kwargs)
        raise


async def edit_panel(
    query,
    panel: RichPanel,
    *,
    disable_web_page_preview: bool = True,
) -> bool:
    """Edit an existing callback query message into a new RichPanel."""
    html_text, markup = panel.to_html_and_markup()
    try:
        await query.edit_message_text(
            html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=markup,
            disable_web_page_preview=disable_web_page_preview,
        )
        return True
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
    """Convenience builder for concise status/action cards using rich_panel layout."""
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
