"""Night Mode — auto-deletes stickers and GIFs from 12:00 AM to 07:00 AM IST."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

import config
import database as dbase
from cache import TTLCache
from common import T, dual_command, q, say

log = logging.getLogger("nightmode")

IST = timezone(timedelta(hours=5, minutes=30), "IST")
NIGHT_START_HOUR = 0
NIGHT_END_HOUR = 7
ANNOUNCE = True
EXEMPT_ADMINS = True
EXEMPT_BOTS = True
TICK_SECONDS = 20

COMMANDS = [("nightmode", "Night mode: lock stickers & GIFs 12–7 AM IST")]

_fmt = lambda h: datetime(2000, 1, 1, h).strftime("%I:%M %p")
WINDOW = f"{_fmt(NIGHT_START_HOUR)} to {_fmt(NIGHT_END_HOUR)}"

HELP_TXT = (
    "<b>🌙 Night Mode — Sticker &amp; GIF Lock</b>\n\n"
    f"Keeps the chat calm at night: from <b>{WINDOW} (IST)</b> every sticker and GIF is deleted automatically.\n\n"
    "<b>Commands (admins):</b>\n"
    "• <code>/nightmode on</code> (or <code>.nightmode on</code>) — enable for this chat.\n"
    "• <code>/nightmode off</code> (or <code>.nightmode off</code>) — disable.\n"
    "• <code>/nightmode</code> — show status.\n\n"
    "<i>Switches on at 12 AM and off at 7 AM IST automatically. Admins are never affected.</i>"
)

_chats: dict[int, str] = {}
_loaded = False
_admin_cache: TTLCache = TTLCache(maxsize=5000, ttl=300.0)
_del_warned: TTLCache = TTLCache(maxsize=2000, ttl=3600.0)


def _now() -> datetime:
    return datetime.now(IST)


def is_night(now: datetime | None = None) -> bool:
    h = (now or _now()).hour
    if NIGHT_START_HOUR <= NIGHT_END_HOUR:
        return NIGHT_START_HOUR <= h < NIGHT_END_HOUR
    return h >= NIGHT_START_HOUR or h < NIGHT_END_HOUR


def _state(now: datetime | None = None) -> str:
    return "night" if is_night(now) else "day"


async def _load() -> None:
    global _loaded
    for d in await dbase.nightmode_enabled():
        _chats.setdefault(d["chat_id"], d["state"])
    _loaded = True
    log.info("[nightmode] loaded %d chat(s) from MongoDB", len(_chats))


def _arg(msg) -> str:
    parts = (msg.text or msg.caption or "").split()
    return parts[1].lower() if len(parts) > 1 else ""


def _phase_text(now: datetime) -> str:
    return "🌙 night — lock is active" if is_night(now) else "☀️ day — lock is not active"


async def _can_manage(ctx, chat, msg, user) -> bool:
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return True
    if not user:
        return False
    if user.id in config.OWNERS:
        return True
    try:
        m = await ctx.bot.get_chat_member(chat.id, user.id)
    except TelegramError:
        return False
    return m.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)


async def _bot_can_delete(ctx, chat_id: int):
    try:
        me = await ctx.bot.get_chat_member(chat_id, ctx.bot.id)
    except TelegramError:
        return None
    if me.status == ChatMemberStatus.OWNER:
        return True
    return me.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(me, "can_delete_messages", False))


async def _admin_ids(bot, chat_id: int):
    hit, ids = _admin_cache.get_with_hit(chat_id)
    if hit:
        return ids
    try:
        admins = await bot.get_chat_administrators(chat_id)
    except TelegramError as e:
        log.warning("[nightmode] admin list failed for %s: %s", chat_id, e)
        return None
    ids = {a.user.id for a in admins}
    _admin_cache.set(chat_id, ids)
    return ids


async def nightmode_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or chat.type == ChatType.PRIVATE:
        return
    arg = _arg(msg)
    now = _now()

    if arg in ("", "status"):
        on = chat.id in _chats
        await say(
            ctx,
            chat.id,
            T(
                f"<blockquote><b>🌙 Night Mode — {'ON' if on else 'OFF'}</b>\n\n"
                f"Window: {WINDOW} (IST)\n"
                f"Now: {now.strftime('%I:%M %p')} IST — {_phase_text(now) if on else 'not enabled in this chat'}</blockquote>"
            ),
            reply_to=msg.message_id,
        )
        return

    if arg not in ("on", "off"):
        await say(ctx, chat.id, T("<blockquote>Use <code>/nightmode on</code> or <code>/nightmode off</code>.</blockquote>"), reply_to=msg.message_id)
        return

    if not await _can_manage(ctx, chat, msg, user):
        await say(ctx, chat.id, T("<blockquote>Only admins can change night mode.</blockquote>"), reply_to=msg.message_id)
        return

    try:
        if arg == "on":
            if chat.id in _chats:
                await say(ctx, chat.id, T("<blockquote>Night mode is already ON in this chat.</blockquote>"), reply_to=msg.message_id)
                return
            state = _state(now)
            await dbase.nightmode_set(chat.id, True, by=user.id if user else 0, state=state)
            _chats[chat.id] = state
            warn = ""
            if await _bot_can_delete(ctx, chat.id) is False:
                warn = "\n\n⚠️ I can't delete messages here — give me the <b>Delete Messages</b> right."
            await say(
                ctx,
                chat.id,
                T(
                    f"<blockquote><b>🌙 Night Mode — ON</b>\n\n"
                    f"Stickers and GIFs are deleted every night from {WINDOW} (IST).\n"
                    f"Now: {_phase_text(now)}{warn}</blockquote>"
                ),
                reply_to=msg.message_id,
            )
        else:
            if chat.id not in _chats:
                await say(ctx, chat.id, T("<blockquote>Night mode is already OFF in this chat.</blockquote>"), reply_to=msg.message_id)
                return
            await dbase.nightmode_set(chat.id, False)
            _chats.pop(chat.id, None)
            await say(ctx, chat.id, T("<blockquote><b>☀️ Night Mode — OFF</b>\n\nStickers and GIFs are allowed again.</blockquote>"), reply_to=msg.message_id)
    except TelegramError:
        raise
    except Exception as e:
        log.error("[nightmode] database error: %s", e)
        await say(ctx, chat.id, T("<blockquote>⚠️ Database error — night mode was not changed.</blockquote>"), reply_to=msg.message_id)


async def on_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat or chat.id not in _chats or not is_night():
        return
    user = msg.from_user
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return
    if getattr(msg, "is_automatic_forward", False):
        return
    if EXEMPT_BOTS and user and user.is_bot:
        return
    if EXEMPT_ADMINS and user:
        admins = await _admin_ids(ctx.bot, chat.id)
        if admins is None or user.id in admins or user.id in config.OWNERS:
            return
    try:
        await msg.delete()
    except TelegramError as e:
        if chat.id not in _del_warned:
            _del_warned.set(chat.id, True)
            log.warning("[nightmode] can't delete in %s: %s", chat.id, e)


def _gone(e: TelegramError) -> bool:
    s = str(e).lower()
    return (
        isinstance(e, Forbidden) and any(k in s for k in ("kicked", "not a member", "deactivated", "blocked"))
    ) or (isinstance(e, BadRequest) and "chat not found" in s)


async def _remember(chat_id: int, state: str):
    _chats[chat_id] = state
    try:
        await dbase.nightmode_set_state(chat_id, state)
    except Exception as e:
        log.warning("[nightmode] saving state for %s failed: %s", chat_id, e)


async def _announce(app, chat_id: int, state: str):
    if ANNOUNCE:
        if state == "night":
            text = T(f"<b>🌙 Night Mode — Started</b>\n\nStickers and GIFs are locked until {_fmt(NIGHT_END_HOUR)} (IST).")
        else:
            text = T("<b>☀️ Night Mode — Ended</b>\n\nStickers and GIFs are allowed again.")
        try:
            try:
                await app.bot.send_message(chat_id, q(text), parse_mode=ParseMode.HTML)
            except RetryAfter as e:
                ra = e.retry_after
                await asyncio.sleep((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1)
                await app.bot.send_message(chat_id, q(text), parse_mode=ParseMode.HTML)
        except ChatMigrated as e:
            new_id = e.new_chat_id
            _chats[new_id] = _chats.pop(chat_id, state)
            with suppress(Exception):
                await dbase.nightmode_migrate(chat_id, new_id)
            return
        except TelegramError as e:
            if _gone(e):
                _chats.pop(chat_id, None)
                with suppress(Exception):
                    await dbase.nightmode_delete(chat_id)
                return
            if not isinstance(e, BadRequest):
                return
    await _remember(chat_id, state)


async def _tick(app):
    global _loaded
    if not _loaded:
        try:
            await _load()
        except Exception as e:
            log.error("[nightmode] load failed: %s", e)
            return
    state = _state()
    for chat_id, last in list(_chats.items()):
        if last != state:
            try:
                await _announce(app, chat_id, state)
            except Exception:
                log.exception("[nightmode] announce to %s crashed", chat_id)
            await asyncio.sleep(0.05)


async def scheduler(app):
    while True:
        try:
            await _tick(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[nightmode] tick failed")
        await asyncio.sleep(TICK_SECONDS)


async def start(app):
    try:
        await _load()
    except Exception as e:
        log.error("[nightmode] startup load failed: %s", e)
    app.bot_data["nightmode_task"] = asyncio.get_running_loop().create_task(scheduler(app), name="nightmode")


async def stop(app):
    task = app.bot_data.pop("nightmode_task", None)
    if task:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


def register(app):
    dual_command(app, "nightmode", nightmode_cmd, group_only=True, anon_verify=True)
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & (filters.Sticker.ALL | filters.ANIMATION), on_media, block=False),
        group=config.NIGHTMODE_GROUP,
    )
