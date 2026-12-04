"""Instagram Downloader Module powered by OneGrab API with 6-Key Daily Quota Pool (200 req/day per key).

Commands:
  /ig <url>    (aliases: /insta, /reel, /dl — also supports replying to a message with an IG link)
  /igquota     (hidden owner command showing live per-key daily usage out of 200/key)

Caption:
  <tg-emoji emoji-id="5220046725493828505">✨</tg-emoji> By @Nobara_Xprobot (styled in unified bold-italic font)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import tempfile
import threading
from collections import OrderedDict
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from telegram import ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

import config
import rich_panel as rp
from cache import TTLCache
from common import T, dual_command, esc, is_bot_owner, strip_custom_emojis

log = logging.getLogger("instagram")

ONEGRAB_ENDPOINT = "https://api.onegrab.fun/api/track"
DAILY_LIMIT_PER_KEY = 200
IG_CAPTION_EMOJI_ID = "5220046725493828505"
MAX_BOT_UPLOAD_BYTES = 48 * 1024 * 1024
IST = timezone(timedelta(hours=5, minutes=30), "IST")

IG_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am|ddinstagram\.com)/[^\s<>\"']+",
    re.IGNORECASE,
)
# Auto-download regex matches Reel / Post / TV / Stories / Share URLs (skips bare profile URLs)
IG_MEDIA_URL_RE = re.compile(
    r"https?://(?:www\.|m\.)?(?:instagram\.com|instagr\.am|ddinstagram\.com)/"
    r"(?:(?:reel|reels|p|tv|stories|share)/[^\s<>\"']+)",
    re.IGNORECASE,
)
_RECENT_REGEX_DL = TTLCache(maxsize=2000, ttl=15.0)
_PENDING_IG: OrderedDict[str, dict] = OrderedDict()

HELP_TXT = (
    "<b>📥 Instagram Downloader</b>\n\n"
    "• <b>Auto-Detect:</b> Paste any Instagram Reel, Post, TV, or Story link — a Rich Panel with a <b>Click to Download</b> button appears automatically!\n"
    "• <code>/ig &lt;link&gt;</code> (or <code>/insta</code>, <code>/reel</code>, <code>/dl</code>) — "
    "download Instagram media directly or by replying to a link"
)

COMMANDS = [
    ("ig", "Download Instagram Reel, Post, or Video"),
    ("insta", "Download Instagram media from link"),
    ("reel", "Download Instagram Reel from link"),
]


def build_ig_caption(bot_username: str | None = None) -> str:
    """Consistent bold-italic branded caption with custom premium emoji 5220046725493828505."""
    handle = f"@{(bot_username or 'Nobara_Xprobot').lstrip('@')}"
    return T(f'<tg-emoji emoji-id="{IG_CAPTION_EMOJI_ID}">✨</tg-emoji> <b>By {handle}</b>')


class OneGrabKeyPool:
    """Thread/async-safe round-robin API key manager enforcing 200 req/day per key with disk persistence."""

    def __init__(
        self,
        keys: list[str] | tuple[str, ...],
        *,
        daily_limit: int = DAILY_LIMIT_PER_KEY,
        state_file: Path | str | None = None,
    ):
        self.keys: list[str] = [k.strip() for k in keys if k and k.strip()]
        self.daily_limit = int(daily_limit)
        self.state_file = Path(state_file) if state_file else (config.DATA_DIR / "onegrab_quota.json")
        self._lock = threading.Lock()
        self._day: str = self._today()
        self._counts: dict[str, int] = {k: 0 for k in self.keys}
        self._cursor: int = 0
        self._load()

    @staticmethod
    def _today() -> str:
        return datetime.now(IST).strftime("%Y-%m-%d")

    def _reset_if_new_day(self) -> None:
        today = self._today()
        if today != self._day:
            self._day = today
            self._counts = {k: 0 for k in self.keys}
            self._cursor = 0
            self._save()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            if raw.get("day") == self._today() and isinstance(raw.get("counts"), dict):
                for k in self.keys:
                    self._counts[k] = min(self.daily_limit, max(0, int(raw["counts"].get(k, 0))))
        except Exception as e:
            log.debug("onegrab quota load skipped: %s", e)

    def _save(self) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {"day": self._day, "counts": {k: self._counts.get(k, 0) for k in self.keys}}
            self.state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except Exception as e:
            log.debug("onegrab quota save skipped: %s", e)

    def acquire(self, exclude: set[str] | None = None) -> tuple[int, str] | None:
        """Reserve 1 request slot from the next available key (< daily_limit). Returns (key_idx, key) or None."""
        excl = exclude or set()
        with self._lock:
            self._reset_if_new_day()
            n = len(self.keys)
            if n == 0:
                return None
            for offset in range(n):
                idx = (self._cursor + offset) % n
                key = self.keys[idx]
                if key in excl:
                    continue
                if self._counts.get(key, 0) < self.daily_limit:
                    self._counts[key] = self._counts.get(key, 0) + 1
                    self._cursor = (idx + 1) % n
                    self._save()
                    return idx + 1, key
            return None

    def mark_exhausted(self, key: str) -> None:
        """Immediately mark a key as exhausted for today (e.g., on upstream HTTP 429)."""
        with self._lock:
            self._reset_if_new_day()
            if key in self._counts:
                self._counts[key] = self.daily_limit
                self._save()

    def summary(self) -> dict:
        with self._lock:
            self._reset_if_new_day()
            per_key = [
                {
                    "index": i + 1,
                    "prefix": k[:8] + "…",
                    "used": self._counts.get(k, 0),
                    "limit": self.daily_limit,
                }
                for i, k in enumerate(self.keys)
            ]
            total_used = sum(x["used"] for x in per_key)
            total_limit = len(self.keys) * self.daily_limit
            return {
                "day": self._day,
                "used": total_used,
                "limit": total_limit,
                "remaining": max(0, total_limit - total_used),
                "keys": per_key,
            }


KEY_POOL = OneGrabKeyPool(config.ONEGRAB_API_KEYS, daily_limit=DAILY_LIMIT_PER_KEY)


def _is_page_url(url: str) -> bool:
    low = (url or "").lower()
    return any(host in low for host in ("instagram.com/", "instagr.am/", "ddinstagram.com/", "youtube.com/", "youtu.be/"))


def _extract_media_urls(data: object) -> list[str]:
    """Extract downloadable CDN media URL(s) from OneGrab JSON responses (never echoing the IG page URL)."""
    if isinstance(data, dict):
        # Primary single-track response (OneGrab returns {"cdnurl": "...", "url": "<original_ig_page>"})
        for field in ("cdnurl", "cdn_url", "video_url", "download_url", "media_url"):
            val = data.get(field)
            if isinstance(val, str) and val.startswith(("http://", "https://")) and not _is_page_url(val):
                return [val]

        # Carousel / nested media list fallback
        urls: list[str] = []
        for nested in ("medias", "media", "items", "data", "result"):
            sub = data.get(nested)
            if isinstance(sub, (dict, list)):
                for u in _extract_media_urls(sub):
                    if u not in urls:
                        urls.append(u)
        if urls:
            return urls

        # Last-resort "url" key ONLY if it's a direct CDN/media link and not the original IG page URL
        val = data.get("url")
        if isinstance(val, str) and val.startswith(("http://", "https://")) and not _is_page_url(val):
            return [val]
        return []

    if isinstance(data, list):
        urls = []
        for item in data:
            for u in _extract_media_urls(item):
                if u not in urls:
                    urls.append(u)
        return urls
    return []


async def fetch_instagram_media(ig_url: str) -> tuple[list[str], str | None]:
    """Call https://api.onegrab.fun/api/track rotating across available keys (200 req/day each).

    Returns `(media_urls, error_message)`.
    """
    if not KEY_POOL.keys:
        return [], "No OneGrab API keys configured."

    tried_keys: set[str] = set()
    last_err = "Failed to fetch Instagram media."

    async with httpx.AsyncClient(
        timeout=25.0,
        follow_redirects=True,
        headers={"User-Agent": config.GLOBAL_USER_AGENT},
    ) as client:
        for _attempt in range(len(KEY_POOL.keys)):
            picked = KEY_POOL.acquire(exclude=tried_keys)
            if picked is None:
                st = KEY_POOL.summary()
                return [], f"Daily download quota reached ({st['used']}/{st['limit']}). Resets at midnight IST."

            key_idx, api_key = picked
            tried_keys.add(api_key)

            # Request video=true first for Reels/videos; if empty, also try video=false for single-track responses
            for video_flag in ("true", "false"):
                try:
                    resp = await client.get(
                        ONEGRAB_ENDPOINT,
                        params={"url": ig_url, "video": video_flag},
                        headers={"X-API-Key": api_key},
                    )
                    if resp.status_code in (402, 429):
                        KEY_POOL.mark_exhausted(api_key)
                        last_err = f"Key #{key_idx} rate-limited ({resp.status_code}), rotating..."
                        log.info("[instagram] %s", last_err)
                        break  # try next key
                    if resp.status_code in (401, 403):
                        KEY_POOL.mark_exhausted(api_key)
                        last_err = f"Key #{key_idx} unauthorized ({resp.status_code}), rotating..."
                        log.warning("[instagram] %s", last_err)
                        break  # try next key

                    resp.raise_for_status()
                    payload = resp.json()
                    urls = _extract_media_urls(payload)
                    if urls:
                        return urls, None
                    last_err = str(payload.get("error") or payload.get("message") or "No downloadable media returned.")
                except httpx.HTTPStatusError as e:
                    last_err = f"API HTTP {e.response.status_code}"
                except Exception as e:
                    last_err = str(e)

    return [], last_err


def _status_id(sent_msg) -> int | None:
    if sent_msg is None:
        return None
    if isinstance(sent_msg, dict):
        return sent_msg.get("message_id")
    return getattr(sent_msg, "message_id", None)


async def _send_media_with_caption(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    media_url: str,
    caption: str,
    reply_to_id: int,
) -> None:
    """Download CDN media to temp file and send via Telegram with fallback for custom emoji caption."""
    rp_arg = ReplyParameters(message_id=reply_to_id, allow_sending_without_reply=True)

    async def _send_file(fpath: str, is_photo: bool, cap: str):
        with open(fpath, "rb") as fh:
            if is_photo:
                await ctx.bot.send_photo(
                    chat_id,
                    photo=fh,
                    caption=cap,
                    parse_mode=ParseMode.HTML,
                    reply_parameters=rp_arg,
                )
            else:
                await ctx.bot.send_video(
                    chat_id,
                    video=fh,
                    filename=os.path.basename(fpath),
                    caption=cap,
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                    reply_parameters=rp_arg,
                )

    with tempfile.TemporaryDirectory() as td:
        async with httpx.AsyncClient(
            timeout=60.0,
            follow_redirects=True,
            headers={"User-Agent": config.GLOBAL_USER_AGENT},
        ) as client:
            async with client.stream("GET", media_url) as r:
                r.raise_for_status()
                ctype = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
                if ctype.startswith(("text/", "application/json")):
                    raise ValueError(f"Non-media response returned ({ctype})")
                is_photo = ctype.startswith("image/") or media_url.split("?")[0].lower().endswith(
                    (".jpg", ".jpeg", ".png", ".webp")
                )
                ext = ".jpg" if is_photo else ".mp4"
                fpath = os.path.join(td, f"insta{ext}")
                total = 0
                with open(fpath, "wb") as out:
                    async for chunk in r.aiter_bytes(chunk_size=131072):
                        total += len(chunk)
                        if total > MAX_BOT_UPLOAD_BYTES:
                            raise ValueError(f"Media exceeds Telegram 50 MB Bot API upload limit ({total / (1024 * 1024):.1f} MB).")
                        out.write(chunk)
                if total < 1024:
                    raise ValueError(f"Downloaded media is empty ({total} bytes)")

        try:
            await _send_file(fpath, is_photo, caption)
        except BadRequest as e:
            if "emoji" in str(e).lower():
                await _send_file(fpath, is_photo, strip_custom_emojis(caption))
            else:
                raise


def _extract_ig_link(msg, args: list[str] | None) -> str | None:
    if args:
        m = IG_URL_RE.search(" ".join(args))
        if m:
            return m.group(0)
    rep = getattr(msg, "reply_to_message", None)
    if rep:
        rep_txt = (rep.text or rep.caption or "")
        m = IG_URL_RE.search(rep_txt)
        if m:
            return m.group(0)
    return None


def _detect_ig_kind(url: str) -> str:
    low = (url or "").lower()
    if "/reel/" in low or "/reels/" in low:
        return "Instagram Reel"
    if "/stories/" in low:
        return "Instagram Story"
    if "/tv/" in low:
        return "Instagram Video"
    if "/p/" in low:
        return "Instagram Post"
    return "Instagram Reel"


def _new_pending_ig(chat_id: int, reply_to_id: int, url: str) -> str:
    tok = secrets.token_hex(4)
    _PENDING_IG[tok] = {"chat_id": chat_id, "reply_to_id": reply_to_id, "url": url}
    while len(_PENDING_IG) > 2000:
        _PENDING_IG.popitem(last=False)
    return tok


def build_ig_detect_panel(tok: str, ig_url: str) -> rp.RichPanel:
    """Rich Panel prompt shown when an Instagram link is detected in chat."""
    kind = _detect_ig_kind(ig_url)
    return rp.RichPanel(
        blocks=[
            rp.quote(f"{kind} Detected", emoji_id=IG_CAPTION_EMOJI_ID, fallback="📥"),
            rp.para(
                f"• <b>Type:</b> {kind} (<i>Downloadable</i>)\n"
                f"• Tap the button below to download."
            ),
            rp.divider(),
            rp.row(
                rp.btn("Click to Download", f"igdl:go:{tok}", style="success", icon=IG_CAPTION_EMOJI_ID),
                rp.btn("Close", f"igdl:close:{tok}", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
            rp.footer(),
        ]
    )


async def _deliver_ig_download(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    reply_to_id: int,
    status_id: int | None,
    ig_url: str,
) -> None:
    media_urls, err = await fetch_instagram_media(ig_url)
    if not media_urls:
        if status_id:
            with suppress(Exception):
                await rp.edit_message_panel(
                    ctx.bot,
                    chat_id,
                    status_id,
                    rp.quick_panel("Download Failed", f"❌ {esc(err or 'Could not fetch media.')}", fallback_emoji="🔥"),
                )
        return

    me = ctx.application.bot_data.get("me")
    bot_uname = getattr(me, "username", None) or "Nobara_Xprobot"
    caption = build_ig_caption(bot_uname)

    try:
        for idx, m_url in enumerate(media_urls[:5]):
            await _send_media_with_caption(ctx, chat_id, m_url, caption, reply_to_id)
            if idx < len(media_urls[:5]) - 1:
                await asyncio.sleep(0.4)
        if status_id:
            with suppress(TelegramError):
                await ctx.bot.delete_message(chat_id, status_id)
    except Exception as e:
        if status_id:
            with suppress(Exception):
                await rp.edit_message_panel(
                    ctx.bot,
                    chat_id,
                    status_id,
                    rp.quick_panel(
                        "Upload Failed",
                        f"❌ <code>{esc(e)}</code>",
                        buttons=[rp.row(rp.btn("Direct Download", url=media_urls[0], style="primary"))],
                        fallback_emoji="🔥",
                    ),
                )


async def ig_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return

    ig_url = _extract_ig_link(msg, ctx.args)
    if not ig_url:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Instagram Downloader",
                "Send an Instagram link with <code>/ig &lt;url&gt;</code> (or paste any Instagram Reel/Post link to get a Download button!).",
                fallback_emoji="📥",
            ),
            reply_to=msg.message_id,
        )
        return

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Instagram Downloader", "🔄 Fetching media from Instagram...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    await _deliver_ig_download(ctx, chat.id, msg.message_id, _status_id(status), ig_url)


async def ig_regex_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Detect Instagram Reel/Post/TV/Story links via regex and show a Rich Panel 'Click to Download' prompt."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or (user and user.is_bot):
        return
    raw_text = (msg.text or msg.caption or "").strip()
    if not raw_text or raw_text.startswith((".", "/")):
        return
    m = IG_MEDIA_URL_RE.search(raw_text)
    if not m:
        return
    ig_url = m.group(0).rstrip(").,!?]}>")
    dedup_key = (chat.id, ig_url)
    if dedup_key in _RECENT_REGEX_DL:
        return
    _RECENT_REGEX_DL.set(dedup_key, True)
    tok = _new_pending_ig(chat.id, msg.message_id, ig_url)
    await rp.send_panel(ctx, chat.id, build_ig_detect_panel(tok, ig_url), reply_to=msg.message_id)


async def ig_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) != 3:
        await qy.answer()
        return
    action, tok = parts[1], parts[2]

    if action == "close":
        _PENDING_IG.pop(tok, None)
        await qy.answer("Closed.")
        with suppress(TelegramError):
            await qy.message.delete()
        return

    if action == "go":
        info = _PENDING_IG.pop(tok, None)
        if not info:
            await qy.answer("This download button has expired. Send the link again or use /ig.", show_alert=True)
            return
        await qy.answer("Downloading...")
        await rp.edit_panel(
            qy,
            rp.quick_panel("Instagram Downloader", "🔄 Fetching media from Instagram...", fallback_emoji="🔄"),
        )
        status_id = getattr(qy.message, "message_id", None) if qy.message else None
        await _deliver_ig_download(ctx, info["chat_id"], info["reply_to_id"], status_id, info["url"])
        return

    await qy.answer()


async def igquota_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Hidden owner-only /igquota command showing today's OneGrab 6-key usage."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    st = KEY_POOL.summary()
    lines = [
        f"• <b>Date (IST):</b> <code>{st['day']}</code>",
        f"• <b>Total Used:</b> <code>{st['used']}/{st['limit']}</code> (<b>{st['remaining']}</b> left)",
        "",
    ]
    for k in st["keys"]:
        bar = "🔴" if k["used"] >= k["limit"] else "🟢"
        lines.append(f"{bar} <b>Key #{k['index']}</b> (<code>{k['prefix']}</code>): <code>{k['used']}/{k['limit']}</code>")
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("OneGrab API Quota", "\n".join(lines), fallback_emoji="⚡", include_footer=True),
        reply_to=msg.message_id,
    )


def register(app):
    dual_command(app, ["ig", "insta", "reel", "dl"], ig_cmd, group_only=False)
    dual_command(app, "igquota", igquota_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(ig_cb, pattern=r"^igdl:"))
    app.add_handler(
        MessageHandler(
            (filters.TEXT | filters.CAPTION)
            & ~filters.COMMAND
            & ~filters.UpdateType.EDITED
            & filters.Regex(IG_MEDIA_URL_RE),
            ig_regex_watcher,
        ),
        group=config.INSTAGRAM_GROUP,
    )
