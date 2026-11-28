"""Fun & Anime Reaction Commands (SFW waifu.pics API + interactive Rich Panel Accept buttons)."""
from __future__ import annotations

import logging
import secrets
from collections import OrderedDict

import httpx
from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import replies
import rich_panel as rp
from common import T, dual_command, esc, mention, resolve_target, say

log = logging.getLogger("fun")

BASE_URL = "https://api.waifu.pics"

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
    "• <code>/hug</code> • <code>/kiss</code> (with Rich Panel Accept button!)\n"
    "• <code>/pat</code> • <code>/slap</code> • <code>/kickk</code> • <code>/kill</code>\n\n"
    "<b>Anime SFW Reaction Commands:</b>\n"
    "<code>/waifus</code> <code>/neko</code> <code>/shinobu</code> <code>/megumin</code> "
    "<code>/bully</code> <code>/cuddle</code> <code>/cry</code> <code>/awoo</code> "
    "<code>/lick</code> <code>/smug</code> <code>/bonk</code> <code>/yeet</code> "
    "<code>/blush</code> <code>/smile</code> <code>/wave</code> <code>/highfive</code> "
    "<code>/handhold</code> <code>/nom</code> <code>/bite</code> <code>/glomp</code> "
    "<code>/happy</code> <code>/wink</code> <code>/poke</code> <code>/dance</code> <code>/cringe</code>"
)

COMMANDS = [
    ("hug", "Send a hug request to someone"),
    ("kiss", "Send a kiss request to someone"),
    ("pat", "Give someone a warm pat"),
    ("slap", "Playfully slap someone"),
    ("kickk", "Playfully kick someone"),
    ("kill", "Dramatically defeat someone"),
]

_pending_reqs: OrderedDict[str, dict] = OrderedDict()
_http_client: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            headers={"User-Agent": config.GLOBAL_USER_AGENT},
        )
    return _http_client


async def fetch_sfw_image(category: str) -> str | None:
    try:
        r = await _client().get(f"{BASE_URL}/sfw/{category}")
        r.raise_for_status()
        return r.json().get("url")
    except Exception as e:
        log.debug("fun: fetch %s failed: %s", category, e)
        return None


def _new_req(info: dict) -> str:
    tok = secrets.token_hex(4)
    _pending_reqs[tok] = info
    while len(_pending_reqs) > 2000:
        _pending_reqs.popitem(last=False)
    return tok


async def _send_media(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, url: str | None, caption: str, reply_to: int | None = None):
    if url:
        try:
            if url.lower().endswith(".gif"):
                await ctx.bot.send_animation(chat_id, animation=url, caption=caption, parse_mode=ParseMode.HTML)
            else:
                await ctx.bot.send_photo(chat_id, photo=url, caption=caption, parse_mode=ParseMode.HTML)
            return
        except TelegramError:
            pass
    await say(ctx, chat_id, caption, reply_to=reply_to)


# ───────────────────────── CONSENT-BASED ACTIONS (/hug, /kiss) ─────────────────────────
async def _consent_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str, verb: str, emoji: str):
    msg, chat, user_a = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user_a or chat.type == ChatType.PRIVATE:
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('no_target')}</blockquote>", reply_to=msg.message_id)
        return
    if target.id == ctx.bot.id:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('bot_self')}</blockquote>", reply_to=msg.message_id)
        return
    if target.id == user_a.id:
        await say(ctx, chat.id, T(f"<blockquote>You cannot send a {kind} request to yourself!</blockquote>"), reply_to=msg.message_id)
        return

    tok = _new_req({
        "kind": kind,
        "chat_id": chat.id,
        "a_id": user_a.id,
        "a_name": user_a.first_name or "User",
        "b_id": target.id,
        "b_name": target.first_name or "User",
    })
    panel = rp.quick_panel(
        f"{kind.title()} Request",
        f"{emoji} {mention(target.id, target.first_name)}, {mention(user_a)} wants to {verb} you!\nWill you accept?",
        buttons=[
            rp.row(
                rp.btn("Accept", f"fun:acc:{tok}", style="success"),
                rp.btn("Decline", f"fun:dec:{tok}", style="danger"),
            )
        ],
        fallback_emoji=emoji,
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def hug_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _consent_action(update, ctx, "hug", "hug", "🤗")


async def kiss_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _consent_action(update, ctx, "kiss", "kiss", "💞")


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
    img = await fetch_sfw_image(info["kind"])
    cap = T(
        f"<blockquote>💞 {mention(info['b_id'], info['b_name'])} accepted the <b>{info['kind']}</b> from {mention(info['a_id'], info['a_name'])}! 💞</blockquote>"
    )
    await _send_media(ctx, info["chat_id"], img, cap)


# ───────────────────────── DIRECT ACTIONS (/pat, /slap, /kickk, /kill) ─────────────────────────
async def _direct_action(update: Update, ctx: ContextTypes.DEFAULT_TYPE, api_cat: str, template: str):
    msg, chat, user_a = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user_a or chat.type == ChatType.PRIVATE:
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('no_target')}</blockquote>", reply_to=msg.message_id)
        return
    if target.id == ctx.bot.id:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('bot_self')}</blockquote>", reply_to=msg.message_id)
        return
    if target.id == user_a.id:
        await say(ctx, chat.id, T("<blockquote>You can't do that to yourself!</blockquote>"), reply_to=msg.message_id)
        return

    img = await fetch_sfw_image(api_cat)
    cap = T("<blockquote>" + template.format(a=mention(user_a), b=mention(target.id, target.first_name)) + "</blockquote>")
    await _send_media(ctx, chat.id, img, cap, msg.message_id)


async def pat_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _direct_action(update, ctx, "pat", "🤗 {a} gave a warm pat to {b}! So sweet! 💖")


async def slap_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _direct_action(update, ctx, "slap", "👋 {a} slapped {b}! That must've hurt! 💥")


async def kickk_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _direct_action(update, ctx, "kick", "🥾 {a} kicked {b}! Ouch! 💥")


async def kill_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _direct_action(update, ctx, "kill", "💀 {a} defeated {b}! 😱")


# ───────────────────────── WAIFU.PICS SFW REACTIONS ─────────────────────────
async def reaction_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or not msg.text:
        return
    cmd = msg.text.strip()[1:].split()[0].split("@")[0].lower()
    cat = COMMAND_TO_CATEGORY.get(cmd, cmd)
    url = await fetch_sfw_image(cat)
    if not url:
        await say(ctx, chat.id, T(f"<blockquote>Sorry, couldn't fetch an image for <code>{esc(cat)}</code> right now.</blockquote>"), reply_to=msg.message_id)
        return
    try:
        if url.lower().endswith(".gif"):
            await ctx.bot.send_animation(chat.id, animation=url)
        else:
            await ctx.bot.send_photo(chat.id, photo=url)
    except TelegramError:
        await say(ctx, chat.id, T(f"<blockquote>Couldn't send media in this chat.</blockquote>"), reply_to=msg.message_id)


def register(app):
    dual_command(app, "hug", hug_cmd, group_only=True)
    dual_command(app, "kiss", kiss_cmd, group_only=True)
    dual_command(app, "pat", pat_cmd, group_only=True)
    dual_command(app, "slap", slap_cmd, group_only=True)
    dual_command(app, "kickk", kickk_cmd, group_only=True)
    dual_command(app, "kill", kill_cmd, group_only=True)
    dual_command(app, list(COMMAND_TO_CATEGORY.keys()), reaction_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(fun_cb, pattern=r"^fun:"))
