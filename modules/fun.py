"""Fun & Anime Reaction Commands (nekos.best + otakugifs + waifu.pics + local media + Rich Panel buttons)."""
from __future__ import annotations

import logging
import os
import random
import secrets
from collections import OrderedDict
from pathlib import Path

import httpx
from telegram import InputFile, ReplyParameters, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import replies
import rich_panel as rp
from common import T, dual_command, esc, mention, resolve_target, say

log = logging.getLogger("fun")

# ───────────────────────── MEDIA API SOURCES ─────────────────────────
NEKOSBEST_API = "https://nekos.best/api/v2/"
OTAKUGIFS_API = "https://api.otakugifs.xyz/gif?reaction="
BASE_URL = "https://api.waifu.pics"

# Optional local overrides: drop GIFs/MP4s in media/<action>/ (zero network latency)
MEDIA_DIR = config.BASE_DIR / "media"
LOCAL_MEDIA: dict[str, list[str]] = {}

# Fallback aliases when an API doesn't expose a specific reaction name
CATEGORY_ALIASES: dict[str, list[str]] = {
    "kill": ["kill", "shoot", "yeet"],
    "bonk": ["bonk", "punch", "kick"],
    "kickk": ["kick", "punch", "slap"],
    "waifus": ["waifu"],
}

# ───────────────────────── COMMAND DEFINITIONS ─────────────────────────
TARGETED: dict[str, dict] = {
    "hug": {
        "cat": "hug",
        "kind": "nice",
        "emoji": "🤗",
        "ask": "{b}, {a} wants to give you a hug!\nWill you accept?",
        "done": "💞 {b} accepted the hug from {a}! 💞",
        "desc": "Send a hug request to someone",
    },
    "kiss": {
        "cat": "kiss",
        "kind": "nice",
        "emoji": "💞",
        "ask": "{b}, {a} wants to kiss you!\nWill you accept?",
        "done": "💓 {b} accepted the kiss from {a}! 💓",
        "desc": "Send a kiss request to someone",
    },
    "cuddle": {
        "cat": "cuddle",
        "kind": "nice",
        "emoji": "🥰",
        "ask": "{b}, {a} wants to cuddle with you!\nWill you accept?",
        "done": "🥰 {b} is cuddling with {a}! 💞",
        "desc": "Send a cuddle request to someone",
    },
    "pat": {
        "cat": "pat",
        "kind": "nice",
        "done": "🤗 {a} gave a warm pat to {b}! So sweet! 💖",
        "desc": "Give someone a warm pat",
    },
    "handhold": {
        "cat": "handhold",
        "kind": "nice",
        "done": "🤝 {a} is holding hands with {b}! 💕",
        "desc": "Hold someone's hand",
    },
    "highfive": {
        "cat": "highfive",
        "kind": "nice",
        "done": "🙌 {a} high-fived {b}!",
        "desc": "High-five someone",
    },
    "poke": {
        "cat": "poke",
        "kind": "mean",
        "done": "👉 {a} poked {b}!",
        "desc": "Poke someone",
    },
    "slap": {
        "cat": "slap",
        "kind": "mean",
        "done": "👋 {a} slapped {b}! That must've hurt! 💥",
        "desc": "Playfully slap someone",
    },
    "kickk": {
        "cat": "kick",
        "kind": "mean",
        "done": "🥾 {a} kicked {b}! Ouch! 💥",
        "desc": "Playfully kick someone",
    },
    "kill": {
        "cat": "kill",
        "kind": "mean",
        "done": "💀 {a} defeated {b}! 😱",
        "desc": "Dramatically defeat someone",
    },
    "bite": {
        "cat": "bite",
        "kind": "mean",
        "done": "😬 {a} bit {b}! Chomp!",
        "desc": "Playfully bite someone",
    },
    "bonk": {
        "cat": "bonk",
        "kind": "mean",
        "done": "🔨 {a} bonked {b} on the head!",
        "desc": "Bonk someone on the head",
    },
}

SOLO: dict[str, tuple[str, str]] = {
    "smile": ("😊 {a} is smiling!", "Smile"),
    "blush": ("😳 {a} is blushing!", "Blush"),
    "cry": ("😢 {a} is crying...", "Cry"),
    "happy": ("😄 {a} is so happy!", "Be happy"),
    "wink": ("😉 {a} winked!", "Wink"),
    "dance": ("💃 {a} is dancing!", "Dance"),
    "wave": ("👋 {a} waved hello!", "Wave hello"),
    "smug": ("😏 {a} looks smug.", "Smug face"),
    "cringe": ("😬 {a} is cringing...", "Cringe"),
}

IMAGE_ONLY: dict[str, str] = {
    "waifus": "waifu",
    "neko": "neko",
    "shinobu": "shinobu",
    "megumin": "megumin",
    "bully": "bully",
    "awoo": "awoo",
    "lick": "lick",
    "yeet": "yeet",
    "nom": "nom",
    "glomp": "glomp",
}

# Full map of all 25 SFW reaction categories (kept for compatibility & lookup)
COMMAND_TO_CATEGORY: dict[str, str] = {
    "waifus": "waifu",
    "neko": "neko",
    "shinobu": "shinobu",
    "megumin": "megumin",
    "bully": "bully",
    "cuddle": "cuddle",
    "cry": "cry",
    "awoo": "awoo",
    "lick": "lick",
    "smug": "smug",
    "bonk": "bonk",
    "yeet": "yeet",
    "blush": "blush",
    "smile": "smile",
    "wave": "wave",
    "highfive": "highfive",
    "handhold": "handhold",
    "nom": "nom",
    "bite": "bite",
    "glomp": "glomp",
    "happy": "happy",
    "wink": "wink",
    "poke": "poke",
    "dance": "dance",
    "cringe": "cringe",
}

HELP_TXT = (
    "<b>🎉 Fun &amp; Anime Reactions</b>\n\n"
    "<b>Interactive Group Actions (reply or @username):</b>\n"
    "• <code>/hug</code> • <code>/kiss</code> • <code>/cuddle</code> (with Rich Panel Accept button!)\n"
    "• <code>/pat</code> • <code>/handhold</code> • <code>/highfive</code> • <code>/poke</code>\n"
    "• <code>/slap</code> • <code>/kickk</code> • <code>/kill</code> • <code>/bite</code> • <code>/bonk</code>\n\n"
    "<b>Solo Reactions:</b>\n"
    "<code>/smile</code> <code>/blush</code> <code>/cry</code> <code>/happy</code> "
    "<code>/wink</code> <code>/dance</code> <code>/wave</code> <code>/smug</code> <code>/cringe</code>\n\n"
    "<b>Anime SFW Media:</b>\n"
    "<code>/waifus</code> <code>/neko</code> <code>/shinobu</code> <code>/megumin</code> "
    "<code>/bully</code> <code>/awoo</code> <code>/lick</code> <code>/yeet</code> "
    "<code>/nom</code> <code>/glomp</code>"
)

COMMANDS = [
    ("hug", "Send a hug request to someone"),
    ("kiss", "Send a kiss request to someone"),
    ("cuddle", "Send a cuddle request to someone"),
    ("pat", "Give someone a warm pat"),
    ("slap", "Playfully slap someone"),
    ("kickk", "Playfully kick someone"),
    ("kill", "Dramatically defeat someone"),
    ("bonk", "Bonk someone on the head"),
]

_pending_reqs: OrderedDict[str, dict] = OrderedDict()
_http_client: httpx.AsyncClient | None = None
_NEKOS_CATS: set[str] | None = None
_FILE_IDS: OrderedDict[str, tuple[str, str]] = OrderedDict()  # src -> (kind: 'anim'|'photo', file_id)


def _client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": config.GLOBAL_USER_AGENT},
        )
    return _http_client


def _local_files(action: str) -> list[Path]:
    d = MEDIA_DIR / action
    if not d.is_dir():
        return []
    return [p for p in d.iterdir() if p.suffix.lower() in (".gif", ".mp4", ".png", ".jpg", ".jpeg", ".webp")]


async def _nekos_categories() -> set[str]:
    global _NEKOS_CATS
    if _NEKOS_CATS is None:
        r = await _client().get(NEKOSBEST_API + "endpoints")
        r.raise_for_status()
        _NEKOS_CATS = set(r.json().keys())
    return _NEKOS_CATS


async def _get_media_url(action: str, category: str) -> str | None:
    """Resolve media source in priority order:
    1. Local files in media/<action>/
    2. LOCAL_MEDIA overrides
    3. nekos.best/api/v2/ (verified against /endpoints — zero 404s)
    4. api.otakugifs.xyz/gif?reaction=
    5. api.waifu.pics/sfw/
    """
    files = _local_files(action)
    if files:
        return str(random.choice(files))

    if LOCAL_MEDIA.get(action):
        return random.choice(LOCAL_MEDIA[action])

    names = CATEGORY_ALIASES.get(action) or [category]
    c = _client()

    # 1. nekos.best
    try:
        have = await _nekos_categories()
    except Exception as e:
        log.debug("fun: nekos.best endpoints fetch failed: %r", e)
        have = set()

    for n in names:
        if n not in have:
            continue
        try:
            r = await c.get(NEKOSBEST_API + n)
            if r.status_code == 200:
                res = r.json().get("results") or []
                if res and res[0].get("url"):
                    return res[0]["url"]
        except Exception as e:
            log.debug("fun: nekos.best %s failed: %r", n, e)

    # 2. otakugifs
    for n in names:
        try:
            r = await c.get(OTAKUGIFS_API + n)
            if r.status_code == 200 and r.json().get("url"):
                return r.json()["url"]
        except Exception as e:
            log.debug("fun: otakugifs %s failed: %r", n, e)

    # 3. waifu.pics SFW fallback
    for n in names:
        try:
            r = await c.get(f"{BASE_URL}/sfw/{n}")
            if r.status_code == 200 and r.json().get("url"):
                return r.json()["url"]
        except Exception as e:
            log.debug("fun: waifu.pics %s failed: %r", n, e)

    log.debug("fun: no media source found for %s (%s)", action, category)
    return None


async def fetch_sfw_image(category: str) -> str | None:
    """Fetch a random SFW anime image/GIF URL across nekos.best -> otakugifs -> waifu.pics."""
    return await _get_media_url(category, COMMAND_TO_CATEGORY.get(category, category))


async def _load_bytes(src: str) -> tuple[bytes, str]:
    """Read local file or download remote URL ourselves so Telegram never fails fetching external URLs."""
    if os.path.isfile(src):
        p = Path(src)
        return p.read_bytes(), p.name

    r = await _client().get(src)
    r.raise_for_status()

    ctype = r.headers.get("content-type", "").split(";")[0].strip().lower()
    if not (ctype.startswith("image/") or ctype.startswith("video/")):
        raise ValueError(f"not media (content-type={ctype!r})")
    ext = {
        "image/gif": "gif",
        "video/mp4": "mp4",
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/webp": "webp",
    }.get(ctype)
    if not ext:
        ext = src.split("?")[0].lower().rsplit(".", 1)[-1][:4] or "bin"
    return r.content, f"media.{ext}"


def _cache_file_id(src: str, kind: str, fid: str) -> None:
    _FILE_IDS[src] = (kind, fid)
    while len(_FILE_IDS) > 1000:
        _FILE_IDS.popitem(last=False)


def _new_req(info: dict) -> str:
    tok = secrets.token_hex(4)
    _pending_reqs[tok] = info
    while len(_pending_reqs) > 2000:
        _pending_reqs.popitem(last=False)
    return tok


async def _send_media(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    src: str | None,
    caption: str | None = None,
    reply_to: int | None = None,
) -> bool:
    """Download media bytes and upload via InputFile (with Telegram file_id caching); fallback to HTML text."""
    kw: dict = {"chat_id": chat_id, "parse_mode": ParseMode.HTML}
    if caption is not None:
        kw["caption"] = caption
    if reply_to is not None:
        kw["reply_parameters"] = ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)

    if src:
        try:
            is_url = src.startswith(("http://", "https://"))
            is_file = os.path.isfile(src)

            cached = _FILE_IDS.get(src)
            if cached:
                kind, fid = cached
                try:
                    if kind == "anim":
                        await ctx.bot.send_animation(animation=fid, **kw)
                    else:
                        await ctx.bot.send_photo(photo=fid, **kw)
                    return True
                except TelegramError:
                    _FILE_IDS.pop(src, None)
            elif not (is_url or is_file):
                await ctx.bot.send_animation(animation=src, **kw)
                return True

            data, name = await _load_bytes(src)
            ext = name.rsplit(".", 1)[-1].lower()
            upload = InputFile(data, filename=name)

            if ext in ("gif", "mp4"):
                m = await ctx.bot.send_animation(animation=upload, **kw)
                if getattr(m, "animation", None):
                    _cache_file_id(src, "anim", m.animation.file_id)
            elif ext in ("png", "jpg", "jpeg", "webp"):
                m = await ctx.bot.send_photo(photo=upload, **kw)
                if getattr(m, "photo", None):
                    _cache_file_id(src, "photo", m.photo[-1].file_id)
            else:
                await ctx.bot.send_document(document=upload, **kw)
            return True
        except Exception as e:
            log.debug("fun: sending media failed (%s): %r", src, e)

    if caption:
        await say(ctx, chat_id, caption, reply_to=reply_to)
    return False


# ───────────────────────── TARGETED ACTIONS ─────────────────────────
def _make_targeted(name: str, cfg: dict):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg, chat, user_a = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not chat or not user_a or chat.type == ChatType.PRIVATE:
            return
        target, _ = await resolve_target(update, ctx)
        if not target:
            await say(ctx, chat.id, f"<blockquote>{replies.pick('no_target')}</blockquote>", reply_to=msg.message_id)
            return
        if target.id == ctx.bot.id:
            if cfg.get("kind") == "nice":
                await say(ctx, chat.id, T("<blockquote>Aww, thanks! But I'm just a bot 🥺</blockquote>"), reply_to=msg.message_id)
            else:
                await say(ctx, chat.id, f"<blockquote>{replies.pick('bot_self')}</blockquote>", reply_to=msg.message_id)
            return
        if target.id == user_a.id:
            await say(ctx, chat.id, T("<blockquote>You need someone else for that 😅</blockquote>"), reply_to=msg.message_id)
            return

        if cfg.get("ask"):
            tok = _new_req(
                {
                    "kind": name,
                    "cat": cfg["cat"],
                    "done": cfg["done"],
                    "chat_id": chat.id,
                    "a_id": user_a.id,
                    "a_name": user_a.first_name or "User",
                    "b_id": target.id,
                    "b_name": target.first_name or "User",
                }
            )
            em = cfg.get("emoji", "💖")
            ask_body = cfg["ask"].format(
                a=mention(user_a),
                b=mention(target.id, target.first_name),
            )
            panel = rp.quick_panel(
                f"{name.title()} Request",
                f"{em} {ask_body}",
                buttons=[
                    rp.row(
                        rp.btn("Accept", f"fun:acc:{tok}", style="success"),
                        rp.btn("Decline", f"fun:dec:{tok}", style="danger"),
                    )
                ],
                fallback_emoji=em,
            )
            await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)
            return

        src = await _get_media_url(name, cfg["cat"])
        cap = T(
            "<blockquote>"
            + cfg["done"].format(a=mention(user_a), b=mention(target.id, target.first_name))
            + "</blockquote>"
        )
        await _send_media(ctx, chat.id, src, cap, reply_to=msg.message_id)

    handler.__name__ = f"{name}_cmd"
    return handler


async def fun_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) != 3:
        await qy.answer()
        return
    action, tok = parts[1], parts[2]
    info = _pending_reqs.get(tok)
    if not info:
        await qy.answer("This request has expired.", show_alert=True)
        return
    if qy.from_user.id != info["b_id"]:
        await qy.answer("Only the recipient can respond to this request!", show_alert=True)
        return

    _pending_reqs.pop(tok, None)
    if action == "dec":
        await qy.answer("Declined.")
        await rp.edit_panel(
            qy,
            rp.quick_panel(
                "Request Declined",
                f"{mention(info['b_id'], info['b_name'])} politely declined {mention(info['a_id'], info['a_name'])}'s {info['kind']}.",
                fallback_emoji="💔",
            ),
        )
        return

    await qy.answer("Accepted! 💞")
    try:
        await qy.message.delete()
    except TelegramError:
        pass
    src = await _get_media_url(info["kind"], info.get("cat", info["kind"]))
    done_tpl = info.get("done") or "💞 {b} accepted the <b>" + info["kind"] + "</b> from {a}! 💞"
    cap = T(
        "<blockquote>"
        + done_tpl.format(
            a=mention(info["a_id"], info["a_name"]),
            b=mention(info["b_id"], info["b_name"]),
        )
        + "</blockquote>"
    )
    await _send_media(ctx, info["chat_id"], src, cap)


# ───────────────────────── SOLO REACTIONS ─────────────────────────
def _make_solo(name: str, template: str):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
        if not msg or not chat or not user:
            return
        src = await _get_media_url(name, name)
        cap = T("<blockquote>" + template.format(a=mention(user)) + "</blockquote>")
        await _send_media(ctx, chat.id, src, cap, reply_to=msg.message_id)

    handler.__name__ = f"{name}_cmd"
    return handler


# ───────────────────────── ANIME IMAGE/GIF COMMANDS ─────────────────────────
async def reaction_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or not msg.text:
        return
    cmd = msg.text.strip()[1:].split()[0].split("@")[0].lower()
    cat = IMAGE_ONLY.get(cmd) or COMMAND_TO_CATEGORY.get(cmd, cmd)
    src = await _get_media_url(cmd, cat)
    if not src:
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>Sorry, couldn't fetch media for <code>{esc(cat)}</code> right now.</blockquote>"),
            reply_to=msg.message_id,
        )
        return
    ok = await _send_media(ctx, chat.id, src, None, reply_to=msg.message_id)
    if not ok:
        await say(ctx, chat.id, T("<blockquote>Couldn't send media in this chat.</blockquote>"), reply_to=msg.message_id)


def register(app):
    for name, cfg in TARGETED.items():
        dual_command(app, name, _make_targeted(name, cfg), group_only=True)
    for name, (tpl, _desc) in SOLO.items():
        dual_command(app, name, _make_solo(name, tpl), group_only=False)
    dual_command(app, list(IMAGE_ONLY.keys()), reaction_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(fun_cb, pattern=r"^fun:"))
