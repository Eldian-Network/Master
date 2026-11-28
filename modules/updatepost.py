"""Owner-only /sendpost command: publishes Nobara's interactive Major Update Rich Panel post."""
from __future__ import annotations

import logging
from typing import Any

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, esc, is_bot_owner, is_dev, say

log = logging.getLogger("updatepost")

COMMANDS: list[tuple[str, str]] = []  # owner-only hidden command

UPDATE_SECTIONS: dict[str, dict[str, str]] = {
    "ui": {
        "title": "Native Rich Panel UI & Premium Emojis",
        "emoji": "✨",
        "emoji_id": config.PREMIUM_EMOJIS["✨"],
        "body": (
            "✨ Full Bot API 10.x Rich Panels with pill buttons, dividers &amp; animated custom emojis everywhere.\n"
            "💎 Redesigned <code>/start</code> &amp; <code>/help</code> dashboard + clean group PM redirect.\n"
            "⚡ Rebuilt on async PTB v22 with adaptive flood-wait guard for peak speed."
        ),
    },
    "admin": {
        "title": "Admin Controls & Anonymous Verification",
        "emoji": "👑",
        "emoji_id": config.PREMIUM_EMOJIS["👑"],
        "body": (
            "👑 Interactive 3-page 2×2 rights selector on <code>/promote</code> (Green = ON, Red = OFF).\n"
            "🔧 Includes <code>/fullpromote</code>, <code>/demote</code> (with bot-demote bypass), <code>/title</code> &amp; <code>/admins</code>.\n"
            "🔐 Universal Anonymous Admin Rich Panel verification — tap Verify Admin to run any command safely."
        ),
    },
    "defense": {
        "title": "Guardian, 34 Locks, Antiflood & Night Mode",
        "emoji": "🔐",
        "emoji_id": config.PREMIUM_EMOJIS["🔐"],
        "body": (
            "🔐 <b>Guardian</b> (<code>/guard</code>, <code>/setdelay</code>, <code>/editdelay</code>, <code>/mediadelay</code>, <code>/permit</code>) — restart-safe delayed delete.\n"
            "⚡ <b>34 Locks</b> (<code>/locktypes</code>, <code>/lock</code>, <code>/approve</code>) &amp; <b>Rose Antiflood</b> (<code>/setflood</code>, <code>/setfloodtimer</code>).\n"
            "🌙 <b>Night Mode</b> (<code>/nightmode</code>), <b>Anti-Raid</b> (<code>/raid</code>), <code>/purge</code> &amp; <code>/cleancommand</code> — all safely OFF by default."
        ),
    },
    "ai": {
        "title": "Dual-Model NSFW AI Guard & Word Filter",
        "emoji": "🔥",
        "emoji_id": config.PREMIUM_EMOJIS["🔥"],
        "body": (
            "🔥 <b>NSFW Guard</b> (<code>/nsfw</code>) — NudeNet + ONNX dual AI scanner for photos, stickers, GIFs &amp; videos.\n"
            "💊 <b>Word Filter</b> (<code>/wf</code>) — 3,819+ Hindi, Hinglish &amp; English terms with leetspeak/Unicode evasion detection.\n"
            "🔧 Per-chat sensitivity, custom allowlists, and one-tap unmute/unban buttons."
        ),
    },
    "games": {
        "title": "WordSeek, Fun, Fonts & Utilities",
        "emoji": "💫",
        "emoji_id": config.PREMIUM_EMOJIS["💫"],
        "body": (
            "💫 <b>WordSeek</b> (<code>/new</code>, <code>/new4</code>, <code>/new5</code>, <code>/new6</code>, <code>/hint</code>, <code>/leaderboard</code>) — 4/5/6-letter game with Rich Table leaderboards.\n"
            "💖 <b>Couple &amp; Waifu</b> (<code>/couple</code>, <code>/waifu</code>) + 25 anime reaction commands.\n"
            "🎶 <b>39 Fonts</b> (<code>/font</code>), <code>/all</code> tagger, <code>/tgm</code>/<code>/tgt</code> uploader &amp; <code>/info</code>."
        ),
    },
    "req": {
        "title": "Join Requests, Greetings & Log Channel",
        "emoji": "🎉",
        "emoji_id": config.PREMIUM_EMOJIS["🎉"],
        "body": (
            "🎉 <b>Join Requests</b> (<code>/request on</code>) — Rich Table cards with <code>Accept</code> / <code>Decline</code> buttons &amp; DM verification.\n"
            "✉️ <b>Greetings &amp; Filters</b> (<code>/setwelcome</code>, <code>/setgoodbye</code>, <code>/setrules</code>, <code>/filter</code>) with coloured buttons.\n"
            "🔄 <b>Log Channel</b> (<code>/setlog</code>) &amp; <b>Announcements</b> (<code>/announcements</code>) for full group visibility."
        ),
    },
}


def _add_url(ctx: ContextTypes.DEFAULT_TYPE) -> str:
    me = ctx.application.bot_data.get("me") if ctx and getattr(ctx, "application", None) else None
    username = me.username if me and getattr(me, "username", None) else "Nobara_Xprobot"
    return (
        f"https://t.me/{username}?startgroup=true"
        "&admin=delete_messages+restrict_members+ban_users+pin_messages+invite_users+change_info+promote_members"
    )


def build_update_main_panel(ctx: ContextTypes.DEFAULT_TYPE) -> rp.RichPanel:
    """Short, punchy Nobara Major Update announcement with a Rich Button for every major feature."""
    header = (
        f"{config.BOT_NAME} — Major Update Live!\n"
        f"Version {config.BOT_VERSION}"
    )
    summary = (
        "💎 Nobara has been rebuilt from the ground up — faster, sleeker, and powered by "
        "native Rich Panels, premium emojis, and next-gen group protection.\n\n"
        "✨ Tap any major update below to explore what's new:"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote(header, emoji_id=config.PREMIUM_EMOJIS["✨"], fallback="✨"),
            rp.para(summary),
            rp.divider(),
            rp.row(
                rp.btn("Rich Panel UI", "upd:ui", style="primary", icon=config.PREMIUM_EMOJIS["✨"]),
                rp.btn("Admin & Anon", "upd:admin", style="primary", icon=config.PREMIUM_EMOJIS["👑"]),
            ),
            rp.row(
                rp.btn("Guardian & Locks", "upd:defense", style="primary", icon=config.PREMIUM_EMOJIS["🔐"]),
                rp.btn("NSFW & Filter", "upd:ai", style="primary", icon=config.PREMIUM_EMOJIS["🔥"]),
            ),
            rp.row(
                rp.btn("WordSeek & Fun", "upd:games", style="primary", icon=config.PREMIUM_EMOJIS["💫"]),
                rp.btn("Requests & Logs", "upd:req", style="primary", icon=config.PREMIUM_EMOJIS["🎉"]),
            ),
            rp.divider(),
            rp.row(
                rp.btn("Add Nobara", url=_add_url(ctx), style="success", icon=config.PREMIUM_EMOJIS["💎"]),
                rp.btn("Support", url=config.SUPPORT_URL, style="primary", icon=config.PREMIUM_EMOJIS["🌐"]),
            ),
            rp.footer(),
        ]
    )


def build_update_detail_panel(ctx: ContextTypes.DEFAULT_TYPE, key: str) -> rp.RichPanel:
    sec = UPDATE_SECTIONS.get(key)
    if not sec:
        return build_update_main_panel(ctx)
    return rp.RichPanel(
        blocks=[
            rp.quote(sec["title"], emoji_id=sec["emoji_id"], fallback=sec["emoji"]),
            rp.para(sec["body"]),
            rp.divider(),
            rp.row(
                rp.btn("Back to Update", "upd:main", style="primary", icon=config.PREMIUM_EMOJIS["🔄"]),
                rp.btn("Add Nobara", url=_add_url(ctx), style="success", icon=config.PREMIUM_EMOJIS["💎"]),
            ),
            rp.footer(),
        ]
    )


async def sendpost_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner/Dev-only: /sendpost [chat_id | @channel] — sends the Nobara Update Rich Post."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if not (is_bot_owner(user.id) or is_dev(user.id)):
        return

    target: Any = chat.id
    reply_to: int | None = None
    if ctx.args:
        raw = ctx.args[0].strip()
        target = int(raw) if raw.lstrip("-").isdigit() else raw

    panel = build_update_main_panel(ctx)
    try:
        await rp.send_panel(ctx, target, panel, reply_to=reply_to)
        if target != chat.id:
            await say(
                ctx,
                chat.id,
                T(f"<blockquote>✅ Update post sent to <code>{esc(target)}</code>!</blockquote>"),
                reply_to=msg.message_id,
            )
    except TelegramError as e:
        await say(
            ctx,
            chat.id,
            T(f"<blockquote>❌ Could not send update post to <code>{esc(target)}</code>: <code>{esc(e)}</code></blockquote>"),
            reply_to=msg.message_id,
        )


async def updatepost_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    key = qy.data.split(":", 1)[1] if ":" in qy.data else "main"
    if key == "main":
        await rp.edit_panel(qy, build_update_main_panel(ctx))
    elif key in UPDATE_SECTIONS:
        await rp.edit_panel(qy, build_update_detail_panel(ctx, key))
    await qy.answer()


def register(app):
    dual_command(app, "sendpost", sendpost_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(updatepost_cb, pattern=r"^upd:"))
