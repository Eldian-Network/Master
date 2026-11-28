"""Unauthorized Text / Abuse / ToS Word Filter (Hindi, Hinglish & English, 3,800+ terms)."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import secrets
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from telegram import ChatPermissions, Update
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from common import F, T, dual_command, is_anon_admin, is_full_admin, is_group_admin, mention, say
from modules.guardian import is_user_permitted

log = logging.getLogger("wordfilter")

HELP_TXT = (
    "<b>🚫 Unauthorized Text &amp; Abuse Filter</b>\n"
    "Automatically detects and deletes unauthorized Hindi, Hinglish, and English abuse, "
    "profanity, NSFW text spam, scams, phishing, and ToS violations (3,800+ terms), "
    "including leetspeak, stretched letters, and fancy-font bypasses — on both new &amp; edited messages.\n\n"
    "<b>Commands:</b>\n"
    "• <code>.wf</code> / <code>/wordfilter</code> — open interactive Rich Panel control\n"
    "• <code>.wf on</code> | <code>off</code> — enable / disable filter\n"
    "• <code>.wf delete on|off</code> — toggle deleting offending messages\n"
    "• <code>.wf mode none|warn|mute|ban</code> — penalty action (+ Delete ON/OFF)\n"
    "• <code>.wf add &lt;word&gt;</code> — add a chat-specific banned word/phrase\n"
    "• <code>.wf del &lt;word&gt;</code> — remove a custom banned word\n"
    "• <code>.wf allow &lt;word&gt;</code> — allowlist a word in this chat\n"
    "• <code>.wf unallow &lt;word&gt;</code> — remove from allowlist\n"
    "• <code>.wf cat &lt;name&gt; on|off</code> — toggle category\n"
    "• <code>.wf check &lt;text&gt;</code> — test whether text triggers the filter"
)

COMMANDS = [
    ("wordfilter", "Unauthorized text & abuse filter settings"),
    ("wf", "Shortcut for /wordfilter"),
]

VALID_ACTIONS = ("none", "warn", "mute", "ban")
VALID_MODES = ("delete", "none", "warn", "mute", "ban")


def _wf_settings(cfg: dict) -> tuple[bool, str]:
    """Return (delete_enabled, penalty_action) with backwards compatibility for legacy wf_mode."""
    do_delete = bool(cfg.get("wf_delete", True))
    act = cfg.get("wf_action")
    if act not in VALID_ACTIONS:
        legacy = cfg.get("wf_mode", "delete")
        act = legacy if legacy in ("warn", "mute", "ban") else "none"
    return do_delete, act
_NOTICE_TTL = 12
_cfg_cache: dict[int, tuple[float, dict]] = {}
_actions: OrderedDict[str, dict] = OrderedDict()

# Unicode / leetspeak / obfuscation normalization
_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\u200e\u200f\ufeff\u00ad]")
_REPEAT_RE = re.compile(r"(.)\1{2,}", re.UNICODE)
_TOKEN_RE = re.compile(r"[^\W_]+|[\u0900-\u097f]+", re.UNICODE)
_LEET_TABLE = str.maketrans({
    "@": "a", "4": "a",
    "3": "e",
    "1": "i", "!": "i", "|": "i",
    "0": "o",
    "$": "s", "5": "s",
    "7": "t",
})


def normalize_text(raw: str, *, leet: bool = False, collapse: bool = False) -> str:
    """Normalize fancy Unicode fonts (NFKD), zero-width chars, optional leetspeak & stretching."""
    s = unicodedata.normalize("NFKD", raw or "")
    s = _ZERO_WIDTH_RE.sub("", s)
    s = s.lower()
    if leet:
        s = s.translate(_LEET_TABLE)
    if collapse:
        s = _REPEAT_RE.sub(r"\1", s)
    return s


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


class WordDatabase:
    """Fast in-memory index over data/unauthorized_words.json."""

    def __init__(self, path: Path = config.UNAUTHORIZED_WORDS_FILE):
        self.path = path
        self.categories: dict[str, list[str]] = {}
        self.single_by_cat: dict[str, set[str]] = {}
        self.phrases_by_cat: dict[str, set[str]] = {}
        self.max_phrase_len: int = 1
        self.total_count: int = 0
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            log.warning("wordfilter: %s not found; filter running with custom words only", self.path)
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        cats = data.get("categories") or {}
        if not cats and data.get("words"):
            cats = {"general": data["words"]}

        self.categories = {}
        self.single_by_cat = {}
        self.phrases_by_cat = {}
        max_len = 1
        unique_all: set[str] = set()

        for cat, words in cats.items():
            singles: set[str] = set()
            phrases: set[str] = set()
            cleaned_list: list[str] = []
            for w in words:
                norm = normalize_text(str(w)).strip()
                if len(norm) < 2:
                    continue
                cleaned_list.append(norm)
                unique_all.add(norm)
                toks = _tokenize(norm)
                if len(toks) == 1:
                    singles.add(toks[0])
                    # Also index raw entry (e.g. f*ck, a$$hole)
                    singles.add(norm)
                elif len(toks) > 1:
                    phrase = " ".join(toks)
                    phrases.add(phrase)
                    max_len = max(max_len, len(toks))
            self.categories[cat] = cleaned_list
            self.single_by_cat[cat] = singles
            self.phrases_by_cat[cat] = phrases

        self.max_phrase_len = min(max_len, 6)
        self.total_count = len(unique_all)
        log.info(
            "wordfilter: loaded %d unauthorized terms across %d categories",
            self.total_count,
            len(self.categories),
        )

    def match(
        self,
        text: str,
        *,
        disabled_cats: set[str] | None = None,
        custom_words: list[str] | None = None,
        allow_words: list[str] | None = None,
    ) -> tuple[str, str] | None:
        """Return (matched_term, category) or None if clean."""
        if not text or not text.strip():
            return None

        disabled = disabled_cats or set()
        allow_set = {normalize_text(w).strip() for w in (allow_words or []) if w}

        # Build active custom sets
        custom_singles: set[str] = set()
        custom_phrases: set[str] = set()
        for cw in custom_words or []:
            cn = normalize_text(cw).strip()
            if not cn or cn in allow_set:
                continue
            ctoks = _tokenize(cn)
            if len(ctoks) == 1:
                custom_singles.add(ctoks[0])
                custom_singles.add(cn)
            elif len(ctoks) > 1:
                custom_phrases.add(" ".join(ctoks))

        # Evaluate 3 progressive normalization passes:
        # 1) Unicode NFKD + lowercase
        # 2) Leetspeak normalized
        # 3) Leetspeak + stretched-character collapsed
        variants = [
            normalize_text(text, leet=False, collapse=False),
            normalize_text(text, leet=True, collapse=False),
            normalize_text(text, leet=True, collapse=True),
        ]

        active_cats = [c for c in self.categories if c not in disabled]

        for variant in variants:
            # Raw whitespace tokens (catches masked words like f*ck or a$$hole)
            raw_tokens = [t.strip(".,!?;:\"'()[]{}<>") for t in variant.split()]
            word_tokens = _tokenize(variant)
            token_set = set(word_tokens) | set(raw_tokens)

            # Check custom single words first
            if custom_singles:
                hit = token_set.intersection(custom_singles) - allow_set
                if hit:
                    return next(iter(hit)), "custom"

            # Check built-in single words per category
            for cat in active_cats:
                hit = token_set.intersection(self.single_by_cat[cat]) - allow_set
                if hit:
                    return next(iter(hit)), cat

            # Check multi-word n-gram phrases (2..max_phrase_len)
            n = len(word_tokens)
            if n >= 2:
                ngrams: set[str] = set()
                max_k = min(self.max_phrase_len, n)
                for k in range(2, max_k + 1):
                    for i in range(n - k + 1):
                        ngrams.add(" ".join(word_tokens[i : i + k]))

                if custom_phrases:
                    hit = ngrams.intersection(custom_phrases) - allow_set
                    if hit:
                        return next(iter(hit)), "custom"

                for cat in active_cats:
                    hit = ngrams.intersection(self.phrases_by_cat[cat]) - allow_set
                    if hit:
                        return next(iter(hit)), cat

        return None


WORD_DB = WordDatabase()


# ───────────────────────── CONFIG HELPERS ─────────────────────────
async def _get_cfg(chat_id: int, fresh: bool = False) -> dict:
    now = time.time()
    hit = _cfg_cache.get(chat_id)
    if hit and not fresh and now - hit[0] < 30:
        return hit[1]
    data = await dbase.cfg_get(chat_id) or {}
    _cfg_cache[chat_id] = (now, data)
    return data


async def _save_cfg(chat_id: int, **kw) -> dict:
    await dbase.cfg_set(chat_id, **kw)
    hit = _cfg_cache.get(chat_id)
    base = dict(hit[1]) if hit else {}
    base.update(kw)
    _cfg_cache[chat_id] = (time.time(), base)
    return base


def _new_token(info: dict) -> str:
    tok = secrets.token_hex(4)
    _actions[tok] = info
    while len(_actions) > 2000:
        _actions.popitem(last=False)
    return tok


def _status_panel(chat_id: int, cfg: dict) -> rp.RichPanel:
    enabled = bool(cfg.get("wf_on", False))
    do_delete, action = _wf_settings(cfg)
    disabled_cats = set(cfg.get("wf_disabled_cats") or [])
    custom_cnt = len(cfg.get("wf_custom_words") or [])
    allow_cnt = len(cfg.get("wf_allow_words") or [])
    active_cats = [c for c in WORD_DB.categories if c not in disabled_cats]

    toggle_label = "Disable Filter" if enabled else "Enable Filter"
    toggle_style = "danger" if enabled else "success"
    del_label = "Delete: ON" if do_delete else "Delete: OFF"
    del_style = "success" if do_delete else "danger"

    body = (
        f"Status: <b>{'🟢 ON' if enabled else '🔴 OFF'}</b>\n"
        f"Delete Message: <b>{'🟢 ON' if do_delete else '🔴 OFF'}</b>\n"
        f"Action: <b>{action.upper()}</b>\n"
        f"Dictionary Size: <b>{WORD_DB.total_count:,}</b> terms\n"
        f"Active Categories: <b>{len(active_cats)}/{len(WORD_DB.categories)}</b>\n"
        f"Custom Blocked: <b>{custom_cnt}</b> • Allowlist: <b>{allow_cnt}</b>"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Unauthorized Text Filter", emoji_id=config.HELP_EMOJI_IDS[2], fallback="🚫"),
            rp.para(body),
            rp.expandable_quote(
                "Categories:\n"
                + "\n".join(
                    f"• {'✅' if c not in disabled_cats else '❌'} <code>{c}</code> ({len(WORD_DB.categories[c])})"
                    for c in WORD_DB.categories
                )
            ),
            rp.divider(),
            rp.row(
                rp.btn(toggle_label, f"wf:toggle:{chat_id}", style=toggle_style, icon=config.ON_ICON),
                rp.btn(del_label, f"wf:del:{chat_id}", style=del_style),
            ),
            rp.row(
                rp.btn("None", f"wf:act:{chat_id}:none", style="success" if action == "none" else "primary"),
                rp.btn("Warn", f"wf:act:{chat_id}:warn", style="success" if action == "warn" else "primary"),
            ),
            rp.row(
                rp.btn("Mute", f"wf:act:{chat_id}:mute", style="success" if action == "mute" else "primary"),
                rp.btn("Ban", f"wf:act:{chat_id}:ban", style="success" if action == "ban" else "primary"),
            ),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


async def _auto_delete_later(bot, chat_id: int, msg_id: int, delay: int):
    await asyncio.sleep(delay)
    try:
        await bot.delete_message(chat_id, msg_id)
    except TelegramError:
        pass


# ───────────────────────── WATCHER ─────────────────────────
async def _wordfilter_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if user.is_bot or is_anon_admin(update) or msg.sender_chat:
        return

    text = msg.text or msg.caption or ""
    if not text:
        return

    # Skip commands from admins
    if await is_group_admin(ctx, chat.id, user.id):
        return

    cfg = await _get_cfg(chat.id)
    if not cfg.get("wf_on", False):
        return

    if cfg.get("wf_permit_bypass", False) and await is_user_permitted(chat.id, user.id, user.username):
        return

    disabled_cats = set(cfg.get("wf_disabled_cats") or [])
    res = WORD_DB.match(
        text,
        disabled_cats=disabled_cats,
        custom_words=cfg.get("wf_custom_words") or [],
        allow_words=cfg.get("wf_allow_words") or [],
    )
    if not res:
        return

    matched_term, category = res
    do_delete, action = _wf_settings(cfg)
    deleted = False
    if do_delete:
        try:
            await ctx.bot.delete_message(chat.id, msg.message_id)
            deleted = True
        except TelegramError as e:
            log.debug("[wordfilter] could not delete msg %s in %s: %s", msg.message_id, chat.id, e)

    if not deleted and action == "none":
        return

    log.info(
        "[wordfilter] hit msg=%s user=%s chat=%s cat=%s delete=%s action=%s",
        msg.message_id, user.id, chat.id, category, deleted, action,
    )

    if action == "none":
        sent = await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Unauthorized Text Removed",
                f"{mention(user.id, user.first_name)} — your message violated group language / ToS policy "
                f"(<code>{category}</code>) and was deleted.",
                fallback_emoji="🚫",
            ),
        )
        if hasattr(sent, "message_id"):
            asyncio.create_task(_auto_delete_later(ctx.bot, chat.id, sent.message_id, _NOTICE_TTL))
        return

    if action == "warn":
        warn_limit = int(cfg.get("warn_limit", 3))
        count = await dbase.warn_add(chat.id, user.id, reason=f"Unauthorized text ({category})")
        if count >= warn_limit:
            await dbase.warn_reset(chat.id, user.id)
            action = "mute"  # escalate to mute
        else:
            del_note = " Message deleted." if deleted else ""
            sent = await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel(
                    "Warning Issued",
                    f"{mention(user.id, user.first_name)} received warning <b>{count}/{warn_limit}</b> "
                    f"for unauthorized text (<code>{category}</code>).{del_note}",
                    fallback_emoji="⚠️",
                ),
            )
            if hasattr(sent, "message_id"):
                asyncio.create_task(_auto_delete_later(ctx.bot, chat.id, sent.message_id, _NOTICE_TTL))
            return

    if action == "mute":
        try:
            await ctx.bot.restrict_chat_member(
                chat.id,
                user.id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=datetime.now(timezone.utc) + timedelta(hours=1),
            )
            tok = _new_token({"chat": chat.id, "user": user.id, "name": user.first_name})
            del_note = " Message deleted." if deleted else ""
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel(
                    "User Muted (1h)",
                    f"{mention(user.id, user.first_name)} was muted for sending unauthorized text (<code>{category}</code>).{del_note}",
                    buttons=[rp.row(rp.btn("Unmute", f"wf:unmute:{tok}", style="primary", icon=config.UNMUTE_ICON))],
                    fallback_emoji="🔇",
                ),
            )
        except TelegramError as e:
            log.warning("[wordfilter] mute failed in %s: %s", chat.id, e)
        return

    if action == "ban":
        try:
            await ctx.bot.ban_chat_member(chat.id, user.id)
            tok = _new_token({"chat": chat.id, "user": user.id, "name": user.first_name})
            del_note = " Message deleted." if deleted else ""
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel(
                    "User Banned",
                    f"{mention(user.id, user.first_name)} was banned for sending unauthorized text (<code>{category}</code>).{del_note}",
                    buttons=[rp.row(rp.btn("Unban", f"wf:unban:{tok}", style="success"))],
                    fallback_emoji="🔨",
                ),
            )
        except TelegramError as e:
            log.warning("[wordfilter] ban failed in %s: %s", chat.id, e)


# ───────────────────────── COMMANDS & CALLBACKS ─────────────────────────
async def wordfilter_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await say(ctx, chat.id, T("<blockquote>Use this command in a group.</blockquote>"), reply_to=msg.message_id)
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only admins with Delete Messages permission can configure WordFilter.</blockquote>"), reply_to=msg.message_id)
        return

    args = ctx.args or []
    cfg = await _get_cfg(chat.id, fresh=True)
    if not args:
        await rp.send_panel(ctx, chat.id, _status_panel(chat.id, cfg), reply_to=msg.message_id)
        return

    sub = args[0].lower()
    if sub in ("on", "off"):
        on = sub == "on"
        await _save_cfg(chat.id, wf_on=on)
        await say(ctx, chat.id, T(f"<blockquote>✅ Unauthorized Text Filter turned <b>{'ON' if on else 'OFF'}</b>.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "delete":
        val = args[1].lower() if len(args) > 1 else ""
        if val not in ("on", "off", "yes", "no"):
            await say(ctx, chat.id, T("<blockquote>Usage: <code>.wf delete on|off</code></blockquote>"), reply_to=msg.message_id)
            return
        on = val in ("on", "yes")
        await _save_cfg(chat.id, wf_delete=on)
        await say(ctx, chat.id, T(f"<blockquote>✅ WordFilter delete message turned <b>{'ON' if on else 'OFF'}</b>.</blockquote>"), reply_to=msg.message_id)
        return

    if sub in ("mode", "action"):
        mode = args[1].lower() if len(args) > 1 else ""
        if mode not in VALID_MODES:
            await say(ctx, chat.id, T("<blockquote>Usage: <code>.wf mode none|warn|mute|ban</code> (or <code>.wf delete on|off</code>)</blockquote>"), reply_to=msg.message_id)
            return
        if mode == "delete":
            await _save_cfg(chat.id, wf_delete=True, wf_action="none", wf_mode="delete")
            await say(ctx, chat.id, T("<blockquote>✅ WordFilter set to <b>DELETE ON + NONE</b>.</blockquote>"), reply_to=msg.message_id)
            return
        await _save_cfg(chat.id, wf_action=mode, wf_mode=mode)
        await say(ctx, chat.id, T(f"<blockquote>✅ WordFilter action set to <b>{mode.upper()}</b>.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "add" and len(args) > 1:
        word = normalize_text(" ".join(args[1:])).strip()
        words = list(cfg.get("wf_custom_words") or [])
        if word and word not in words:
            words.append(word)
            await _save_cfg(chat.id, wf_custom_words=words[-500:])
        await say(ctx, chat.id, T(f"<blockquote>✅ Added <code>{html.escape(word)}</code> to this chat's blocked list.</blockquote>"), reply_to=msg.message_id)
        return

    if sub in ("del", "remove") and len(args) > 1:
        word = normalize_text(" ".join(args[1:])).strip()
        words = [w for w in (cfg.get("wf_custom_words") or []) if w != word]
        await _save_cfg(chat.id, wf_custom_words=words)
        await say(ctx, chat.id, T(f"<blockquote>✅ Removed <code>{html.escape(word)}</code> from custom blocked list.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "allow" and len(args) > 1:
        word = normalize_text(" ".join(args[1:])).strip()
        allows = list(cfg.get("wf_allow_words") or [])
        if word and word not in allows:
            allows.append(word)
            await _save_cfg(chat.id, wf_allow_words=allows[-500:])
        await say(ctx, chat.id, T(f"<blockquote>✅ Allowlisted <code>{html.escape(word)}</code> for this chat.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "unallow" and len(args) > 1:
        word = normalize_text(" ".join(args[1:])).strip()
        allows = [w for w in (cfg.get("wf_allow_words") or []) if w != word]
        await _save_cfg(chat.id, wf_allow_words=allows)
        await say(ctx, chat.id, T(f"<blockquote>✅ Removed <code>{html.escape(word)}</code> from allowlist.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "cat" and len(args) >= 3:
        cat = args[1].lower()
        state = args[2].lower()
        if cat not in WORD_DB.categories or state not in ("on", "off"):
            cats_txt = ", ".join(f"<code>{c}</code>" for c in WORD_DB.categories)
            await say(ctx, chat.id, T(f"<blockquote>Usage: <code>.wf cat &lt;name&gt; on|off</code>\nCategories: {cats_txt}</blockquote>"), reply_to=msg.message_id)
            return
        disabled = set(cfg.get("wf_disabled_cats") or [])
        if state == "off":
            disabled.add(cat)
        else:
            disabled.discard(cat)
        await _save_cfg(chat.id, wf_disabled_cats=sorted(disabled))
        await say(ctx, chat.id, T(f"<blockquote>✅ Category <code>{cat}</code> turned <b>{state.upper()}</b>.</blockquote>"), reply_to=msg.message_id)
        return

    if sub == "check" and len(args) > 1:
        sample = " ".join(args[1:])
        res = WORD_DB.match(
            sample,
            disabled_cats=set(cfg.get("wf_disabled_cats") or []),
            custom_words=cfg.get("wf_custom_words") or [],
            allow_words=cfg.get("wf_allow_words") or [],
        )
        if res:
            term, cat = res
            await say(ctx, chat.id, T(f"<blockquote>🚫 Triggered! Matched category <code>{cat}</code> (term: <code>{html.escape(term)}</code>).</blockquote>"), reply_to=msg.message_id)
        else:
            await say(ctx, chat.id, T("<blockquote>✅ Clean — no unauthorized words matched.</blockquote>"), reply_to=msg.message_id)
        return

    await rp.send_panel(ctx, chat.id, _status_panel(chat.id, cfg), reply_to=msg.message_id)


async def wordfilter_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) < 3:
        await qy.answer()
        return
    action = parts[1]

    if action == "toggle":
        chat_id = int(parts[2])
        if not await is_full_admin(ctx, chat_id, qy.from_user.id):
            await qy.answer("Only admins can change this.", show_alert=True)
            return
        cfg = await _get_cfg(chat_id, fresh=True)
        new_on = not bool(cfg.get("wf_on", False))
        cfg = await _save_cfg(chat_id, wf_on=new_on)
        await rp.edit_panel(qy, _status_panel(chat_id, cfg))
        await qy.answer(f"WordFilter {'ON' if new_on else 'OFF'}")
        return

    if action == "del":
        chat_id = int(parts[2])
        if not await is_full_admin(ctx, chat_id, qy.from_user.id):
            await qy.answer("Only admins can change this.", show_alert=True)
            return
        cfg = await _get_cfg(chat_id, fresh=True)
        do_delete, _ = _wf_settings(cfg)
        new_del = not do_delete
        cfg = await _save_cfg(chat_id, wf_delete=new_del)
        await rp.edit_panel(qy, _status_panel(chat_id, cfg))
        await qy.answer(f"Delete {'ON' if new_del else 'OFF'}")
        return

    if action in ("act", "mode") and len(parts) == 4:
        chat_id = int(parts[2])
        mode = parts[3]
        if mode not in VALID_MODES:
            await qy.answer()
            return
        if not await is_full_admin(ctx, chat_id, qy.from_user.id):
            await qy.answer("Only admins can change this.", show_alert=True)
            return
        if mode == "delete":
            cfg = await _save_cfg(chat_id, wf_delete=True, wf_action="none", wf_mode="delete")
        else:
            cfg = await _save_cfg(chat_id, wf_action=mode, wf_mode=mode)
        await rp.edit_panel(qy, _status_panel(chat_id, cfg))
        await qy.answer(f"Action set to {mode.upper()}")
        return

    if action in ("unmute", "unban"):
        info = _actions.get(parts[2])
        if not info:
            await qy.answer("Button expired.", show_alert=True)
            return
        chat_id = info["chat"]
        if not await is_group_admin(ctx, chat_id, qy.from_user.id):
            await qy.answer("Only admins can use this.", show_alert=True)
            return
        try:
            if action == "unmute":
                chat_obj = await ctx.bot.get_chat(chat_id)
                perms = chat_obj.permissions or ChatPermissions(
                    can_send_messages=True, can_send_polls=True,
                    can_send_other_messages=True, can_add_web_page_previews=True,
                )
                await ctx.bot.restrict_chat_member(chat_id, info["user"], permissions=perms)
                await rp.edit_panel(
                    qy,
                    rp.quick_panel(
                        "User Unmuted",
                        f"{mention(info['user'], info['name'])} was unmuted by {mention(qy.from_user.id, qy.from_user.first_name)}.",
                        fallback_emoji="🔊",
                    ),
                )
            else:
                await ctx.bot.unban_chat_member(chat_id, info["user"])
                await rp.edit_panel(
                    qy,
                    rp.quick_panel(
                        "User Unbanned",
                        f"{mention(info['user'], info['name'])} was unbanned by {mention(qy.from_user.id, qy.from_user.first_name)}.",
                        fallback_emoji="🔓",
                    ),
                )
            _actions.pop(parts[2], None)
            await qy.answer("Done ✅")
        except TelegramError as e:
            await qy.answer(f"Failed: {e}", show_alert=True)


def register(app):
    dual_command(app, ["wordfilter", "wf"], wordfilter_cmd, group_only=True, anon_right="delete_messages")
    app.add_handler(CallbackQueryHandler(wordfilter_cb, pattern=r"^wf:"))
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION),
            _wordfilter_watcher,
        ),
        group=config.WORDFILTER_GROUP,
    )
