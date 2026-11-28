"""Antiflood module (Rose-style consecutive + timed flood control with Rich Panel Undo buttons)."""
from __future__ import annotations

import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import (
    ApplicationHandlerStop,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import database as dbase
import rich_panel as rp
from cache import TTLCache
from common import T, dual_command, mention, say

log = logging.getLogger("antiflood")

HELP_TXT = (
    "<b>🌊 Antiflood</b>\n\n"
    "Stops people who send too many messages.\n"
    "Actions: <code>ban</code> / <code>mute</code> / <code>kick</code> / <code>tban</code> / <code>tmute</code> / <code>delete</code>.\n\n"
    "<b>Admin commands:</b>\n"
    "• <code>/flood</code> (or <code>.flood</code>) — current antiflood settings.\n"
    "• <code>/setflood &lt;number/off/no&gt;</code> — consecutive messages to trigger.\n"
    "• <code>/setfloodtimer &lt;count&gt; &lt;duration&gt;</code> — messages within a time window (or <code>off</code>).\n"
    "• <code>/floodmode &lt;action&gt; [duration]</code> — ban/mute/kick/tban/tmute/delete (default: delete).\n"
    "• <code>/clearflood &lt;yes/no/on/off&gt;</code> — delete the flood messages.\n\n"
    "<b>Examples:</b>\n"
    "• <code>/setflood 7</code> • <code>/setfloodtimer 10 30s</code> • <code>/floodmode tban 3d</code>"
)

COMMANDS = [
    ("flood", "Show current antiflood settings"),
    ("setflood", "Set consecutive messages that trigger antiflood"),
    ("setfloodtimer", "Set timed antiflood (count + duration)"),
    ("floodmode", "Set the action taken on flooders"),
    ("clearflood", "Delete the messages that triggered the flood"),
]

DEFAULTS = {
    "limit": 0,
    "timer_count": 0,
    "timer_secs": 0,
    "mode": "delete",
    "mode_secs": 0,
    "clear": False,
}
MODES = ("ban", "mute", "kick", "tban", "tmute", "delete")
MIN_LIMIT = 3
MAX_TIMER_SECS = 86400
MIN_PUNISH_SECS = 30
MAX_PUNISH_SECS = 366 * 86400
_BTN_EMOJI = config.MODULE_EMOJI["moderation"]

# High-throughput bounded runtime caches
_cfg: TTLCache = TTLCache(maxsize=15000, ttl=120.0)
_streak: dict[int, dict] = {}
_timed: dict[int, dict[int, deque]] = {}
_albums: TTLCache = TTLCache(maxsize=10000, ttl=120.0)
_acted: TTLCache = TTLCache(maxsize=20000, ttl=10.0)
_adm_cache: TTLCache = TTLCache(maxsize=25000, ttl=30.0)
_warned: TTLCache = TTLCache(maxsize=5000, ttl=60.0)


async def _get_cfg(cid: int) -> dict:
    c = _cfg.get(cid)
    if c is not None:
        return c
    c = dict(DEFAULTS)
    try:
        doc = await dbase.antiflood_get(cid)
        if doc:
            c.update({k: doc[k] for k in DEFAULTS if k in doc})
    except Exception as e:
        log.warning("antiflood: load failed: %s", e)
        return c
    _cfg.set(cid, c)
    return c


async def _save(cid: int, c: dict) -> None:
    _cfg.set(cid, c)
    try:
        await dbase.antiflood_set(cid, **{k: c[k] for k in DEFAULTS})
    except Exception as e:
        log.warning("antiflood: save failed: %s", e)


def _reset_state(cid: int) -> None:
    _streak.pop(cid, None)
    _timed.pop(cid, None)


_DUR_RE = re.compile(r"(\d+)([smhdw])")
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(s: str) -> int | None:
    s = (s or "").strip().lower()
    if not s or not re.fullmatch(r"(?:\d+[smhdw])+", s):
        return None
    return sum(int(n) * _UNITS[u] for n, u in _DUR_RE.findall(s))


def fmt_secs(sec: int) -> str:
    sec = int(sec)
    parts = []
    for unit, size in (("w", 604800), ("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if sec >= size:
            parts.append(f"{sec // size}{unit}")
            sec %= size
    return " ".join(parts) or "0s"


def _args(msg) -> list[str]:
    text = (msg.text or msg.caption or "").strip()
    return text.split()[1:]


def _anon(update: Update) -> bool:
    m = update.effective_message
    return bool(m and m.sender_chat and m.sender_chat.id == update.effective_chat.id)


async def _reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    await say(ctx, update.effective_chat.id, T(f"<blockquote>{text}</blockquote>"), reply_to=update.effective_message.message_id)


async def _gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    chat, user = update.effective_chat, update.effective_user
    if chat.type == ChatType.PRIVATE:
        await _reply(update, ctx, "This command works only in groups.")
        return False
    if _anon(update) or (user and user.id in config.OWNERS):
        return True
    try:
        m = await ctx.bot.get_chat_member(chat.id, user.id)
    except TelegramError:
        return False
    if m.status == ChatMemberStatus.OWNER:
        return True
    if m.status != ChatMemberStatus.ADMINISTRATOR:
        await _reply(update, ctx, "⚠️ You need to be an admin to use this command.")
        return False
    if not getattr(m, "can_restrict_members", False):
        await _reply(update, ctx, "⚠️ You need the <b>Ban Users</b> right to change antiflood settings.")
        return False
    return True


async def _is_admin(ctx: ContextTypes.DEFAULT_TYPE, cid: int, uid: int) -> bool:
    if uid in config.OWNERS:
        return True
    key = (cid, uid)
    hit, val = _adm_cache.get_with_hit(key)
    if hit:
        return bool(val)
    try:
        m = await ctx.bot.get_chat_member(cid, uid)
        res = m.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    except TelegramError:
        return False
    _adm_cache.set(key, res)
    return res


def _mode_text(c: dict) -> str:
    mode = c["mode"]
    if mode in ("tban", "tmute"):
        return f"{mode} ({fmt_secs(c['mode_secs'])})"
    return mode


# ───────────── commands ─────────────
async def flood_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await _reply(update, ctx, "This command works only in groups.")
        return
    c = await _get_cfg(chat.id)
    cons = f"<code>{c['limit']}</code> messages in a row" if c["limit"] else "<code>off</code>"
    timed = (
        f"<code>{c['timer_count']}</code> messages in <code>{fmt_secs(c['timer_secs'])}</code>"
        if c["timer_count"]
        else "<code>off</code>"
    )
    head = "Not currently enforcing flood control!\n\n" if not c["limit"] and not c["timer_count"] else ""
    panel = rp.quick_panel(
        "Antiflood Settings",
        f"{head}• Consecutive: {cons}\n"
        f"• Timed: {timed}\n"
        f"• Action: <code>{_mode_text(c)}</code>\n"
        f"• Clear flood messages: <code>{'yes' if c['clear'] else 'no'}</code>",
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        emoji_id=config.MODULE_EMOJI["moderation"],
        fallback_emoji="🌊",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=update.effective_message.message_id)


async def setflood_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _gate(update, ctx):
        return
    cid = update.effective_chat.id
    args = _args(update.effective_message)
    if not args:
        await _reply(update, ctx, "Give me a number, or <code>off</code> / <code>no</code> to disable.\nExample: <code>/setflood 7</code>")
        return
    c = await _get_cfg(cid)
    a = args[0].lower()
    if a in ("off", "no", "0"):
        c["limit"] = 0
        _reset_state(cid)
        await _save(cid, c)
        await _reply(update, ctx, "✅ Antiflood has been <b>disabled</b>.")
        return
    if not a.isdigit():
        await _reply(update, ctx, "Unrecognised argument — use a number, <code>off</code> or <code>no</code>.")
        return
    n = int(a)
    if n < MIN_LIMIT:
        await _reply(update, ctx, f"Antiflood has to be either <code>0</code> (disabled), or bigger than <code>{MIN_LIMIT - 1}</code>!")
        return
    if n > 200:
        await _reply(update, ctx, "That's too big — use a number up to <code>200</code>.")
        return
    c["limit"] = n
    _reset_state(cid)
    await _save(cid, c)
    await _reply(update, ctx, f"✅ Antiflood updated — triggers after <code>{n}</code> consecutive messages.")


async def setfloodtimer_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _gate(update, ctx):
        return
    cid = update.effective_chat.id
    args = _args(update.effective_message)
    c = await _get_cfg(cid)
    usage = (
        "Usage: <code>/setfloodtimer &lt;count&gt; &lt;duration&gt;</code>\n"
        "Example: <code>/setfloodtimer 10 30s</code>\n"
        "Disable: <code>/setfloodtimer off</code>"
    )
    if not args:
        await _reply(update, ctx, usage)
        return
    if args[0].lower() in ("off", "no"):
        c["timer_count"] = 0
        c["timer_secs"] = 0
        _reset_state(cid)
        await _save(cid, c)
        await _reply(update, ctx, "✅ Timed antiflood has been <b>disabled</b>.")
        return
    if len(args) < 2 or not args[0].isdigit():
        await _reply(update, ctx, usage)
        return
    count = int(args[0])
    secs = parse_duration(args[1])
    if count < MIN_LIMIT:
        await _reply(update, ctx, f"Count has to be bigger than <code>{MIN_LIMIT - 1}</code>.")
        return
    if count > 200:
        await _reply(update, ctx, "Count is too big — use up to <code>200</code>.")
        return
    if secs is None or secs < 1:
        await _reply(update, ctx, "Invalid duration. Use <code>30s</code>, <code>5m</code>, <code>1h</code> etc.")
        return
    if secs > MAX_TIMER_SECS:
        await _reply(update, ctx, "Duration can be at most <code>1d</code>.")
        return
    c["timer_count"], c["timer_secs"] = count, secs
    _reset_state(cid)
    await _save(cid, c)
    await _reply(update, ctx, f"✅ Timed antiflood enabled — <code>{count}</code> messages in <code>{fmt_secs(secs)}</code>.")


async def floodmode_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _gate(update, ctx):
        return
    cid = update.effective_chat.id
    args = _args(update.effective_message)
    c = await _get_cfg(cid)
    if not args:
        await _reply(
            update,
            ctx,
            f"Current flood action: <code>{_mode_text(c)}</code>\n"
            "Options: <code>ban</code> / <code>mute</code> / <code>kick</code> / <code>tban</code> / <code>tmute</code> / <code>delete</code>",
        )
        return
    mode = args[0].lower()
    if mode not in MODES:
        await _reply(update, ctx, "Unknown action. Use: <code>ban</code> / <code>mute</code> / <code>kick</code> / <code>tban</code> / <code>tmute</code> / <code>delete</code>")
        return
    secs = 0
    if mode in ("tban", "tmute"):
        if len(args) < 2:
            await _reply(update, ctx, f"You need to give a duration.\nExample: <code>/floodmode {mode} 3d</code>")
            return
        secs = parse_duration(args[1])
        if secs is None:
            await _reply(update, ctx, "Invalid duration. Use <code>30m</code>, <code>6h</code>, <code>3d</code> etc.")
            return
        if secs < MIN_PUNISH_SECS or secs > MAX_PUNISH_SECS:
            await _reply(update, ctx, "Duration must be between <code>30s</code> and <code>366d</code>.")
            return
    c["mode"], c["mode_secs"] = mode, secs
    await _save(cid, c)
    await _reply(update, ctx, f"✅ Flood action set to <code>{_mode_text(c)}</code>.")


async def clearflood_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _gate(update, ctx):
        return
    cid = update.effective_chat.id
    args = _args(update.effective_message)
    c = await _get_cfg(cid)
    if not args:
        await _reply(update, ctx, f"Clear flood messages is currently <code>{'on' if c['clear'] else 'off'}</code>.\nUse <code>/clearflood yes</code> or <code>/clearflood no</code>.")
        return
    a = args[0].lower()
    if a in ("yes", "on", "true", "1"):
        c["clear"] = True
        msg = "✅ I'll now <b>delete</b> the messages that trigger the flood."
    elif a in ("no", "off", "false", "0"):
        c["clear"] = False
        msg = "✅ I won't delete flood messages anymore."
    else:
        await _reply(update, ctx, "Unrecognised argument — use <code>yes</code>, <code>no</code>, <code>on</code> or <code>off</code>.")
        return
    await _save(cid, c)
    await _reply(update, ctx, msg)


# ───────────── Rich Panel Undo callback ─────────────
async def undo_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    try:
        _, kind, raw = qy.data.split(":")
        uid = int(raw)
    except (ValueError, AttributeError):
        await qy.answer()
        return
    cid = qy.message.chat_id
    try:
        m = await ctx.bot.get_chat_member(cid, qy.from_user.id)
    except TelegramError:
        await qy.answer("Could not check your rights.", show_alert=True)
        return
    ok = (
        qy.from_user.id in config.OWNERS
        or m.status == ChatMemberStatus.OWNER
        or (m.status == ChatMemberStatus.ADMINISTRATOR and getattr(m, "can_restrict_members", False))
    )
    if not ok:
        await qy.answer("Only admins with the Ban Users right can use this.", show_alert=True)
        return
    try:
        if kind == "m":
            chat = await ctx.bot.get_chat(cid)
            perms = chat.permissions or ChatPermissions(
                can_send_messages=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_invite_users=True,
            )
            await ctx.bot.restrict_chat_member(cid, uid, perms)
            word = "unmuted"
        else:
            await ctx.bot.unban_chat_member(cid, uid, only_if_banned=True)
            word = "unbanned"
    except TelegramError as e:
        log.warning("antiflood: undo failed: %s", e)
        await qy.answer("I couldn't do that. Check my admin rights.", show_alert=True)
        return
    await qy.answer(f"User {word}.")
    try:
        target = (await ctx.bot.get_chat_member(cid, uid)).user
        who = mention(target)
    except TelegramError:
        who = mention(uid, "user")
    await rp.edit_panel(
        qy,
        rp.quick_panel(
            f"User {word.title()}",
            f"✅ {who} has been {word} by {mention(qy.from_user)}.",
            fallback_emoji="🔊" if kind == "m" else "🔓",
        ),
    )


# ───────────── flood watcher ─────────────
async def _delete(ctx: ContextTypes.DEFAULT_TYPE, cid: int, ids) -> str:
    ids = sorted({i for i in ids if i})
    if not ids:
        return "ok"
    try:
        for i in range(0, len(ids), 100):
            await ctx.bot.delete_messages(cid, ids[i : i + 100])
        return "ok"
    except AttributeError:
        pass
    except Forbidden:
        return "noperm"
    except RetryAfter:
        return "fail"
    except BadRequest as e:
        if "rights" in str(e).lower() or "enough" in str(e).lower():
            return "noperm"
    except TelegramError:
        pass
    status = "fail"
    for mid in ids:
        try:
            await ctx.bot.delete_message(cid, mid)
            status = "ok"
        except Forbidden:
            return "noperm"
        except TelegramError:
            pass
    return status


async def _punish(ctx: ContextTypes.DEFAULT_TYPE, cid: int, user, c: dict):
    mode = c["mode"]
    until = None
    if mode in ("tban", "tmute"):
        until = datetime.now(timezone.utc) + timedelta(seconds=c["mode_secs"])
    try:
        if mode == "ban":
            await ctx.bot.ban_chat_member(cid, user.id)
            return "banned", False
        if mode == "tban":
            await ctx.bot.ban_chat_member(cid, user.id, until_date=until)
            return f"banned ({fmt_secs(c['mode_secs'])})", False
        if mode == "kick":
            await ctx.bot.ban_chat_member(cid, user.id)
            await ctx.bot.unban_chat_member(cid, user.id, only_if_banned=True)
            return "kicked", False
        if mode == "mute":
            await ctx.bot.restrict_chat_member(cid, user.id, ChatPermissions.no_permissions())
            return "muted", False
        if mode == "tmute":
            await ctx.bot.restrict_chat_member(cid, user.id, ChatPermissions.no_permissions(), until_date=until)
            return f"muted ({fmt_secs(c['mode_secs'])})", False
    except (Forbidden, BadRequest) as e:
        log.warning("antiflood: punish failed in %s: %s", cid, e)
        return None, True
    except TelegramError as e:
        log.warning("antiflood: punish error in %s: %s", cid, e)
    return None, False


async def _warn_noperm(ctx: ContextTypes.DEFAULT_TYPE, cid: int, what: str):
    if cid in _warned:
        return
    _warned.set(cid, True)
    try:
        await say(ctx, cid, T(f"<blockquote>⚠️ Antiflood: I need the <b>{what}</b> admin right to do this.</blockquote>"))
    except TelegramError:
        pass


async def watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or user.is_bot or msg.sender_chat:
        return

    cid, uid, mid = chat.id, user.id, msg.message_id
    c = await _get_cfg(cid)
    limit, tcount = c["limit"], c["timer_count"]
    if not limit and not tcount:
        return

    # Album dedup
    gid = msg.media_group_id
    if gid:
        key = (cid, gid)
        hit, was_del = _albums.get_with_hit(key)
        if hit:
            if was_del:
                await _delete(ctx, cid, [mid])
                raise ApplicationHandlerStop
            return
        _albums.set(key, False)

    now = time.monotonic()
    hit_flood = False
    ids: list[int] = []
    st = None
    dq = None

    if limit:
        if len(_streak) > 10000:
            _streak.clear()
        st = _streak.get(cid)
        if st is None or st["uid"] != uid:
            st = {"uid": uid, "n": 0, "ids": deque(maxlen=100)}
            _streak[cid] = st
        st["n"] += 1
        st["ids"].append(mid)
        if st["n"] >= limit:
            hit_flood = True
            ids.extend(st["ids"])
    else:
        _streak.pop(cid, None)

    if tcount:
        if len(_timed) > 5000:
            _timed.clear()
        users = _timed.setdefault(cid, {})
        if len(users) > 2000:
            users.clear()
        dq = users.get(uid)
        if dq is None or dq.maxlen != tcount:
            dq = deque(maxlen=tcount)
            users[uid] = dq
        dq.append((now, mid))
        if len(dq) == tcount and now - dq[0][0] <= c["timer_secs"]:
            hit_flood = True
            ids.extend(m for _, m in dq if m)

    if not hit_flood:
        return

    if await _is_admin(ctx, cid, uid):
        if st is not None:
            st["n"] = 0
            st["ids"].clear()
        if dq is not None:
            dq.clear()
        return

    mode = c["mode"]
    delete_only = mode == "delete"
    do_delete = delete_only or c["clear"]

    if st is not None:
        st["n"] = 0
        st["ids"].clear()
    if dq is not None:
        dq.clear()

    note = None
    undo_buttons = None
    if not delete_only:
        key = (cid, uid)
        if key not in _acted:
            _acted.set(key, now, ttl=3.0)
            done, noperm = await _punish(ctx, cid, user, c)
            if done:
                note = (mention(user), done)
                if mode in ("mute", "tmute"):
                    undo_buttons = [rp.row(rp.btn("Unmute", f"afun:m:{uid}", style="primary", icon=_BTN_EMOJI))]
                elif mode in ("ban", "tban"):
                    undo_buttons = [rp.row(rp.btn("Unban", f"afun:b:{uid}", style="primary", icon=_BTN_EMOJI))]
            elif noperm:
                await _warn_noperm(ctx, cid, "Ban Users")

    deleted = False
    if do_delete:
        res = await _delete(ctx, cid, set(ids) | {mid})
        if res == "ok":
            deleted = True
        elif res == "noperm":
            await _warn_noperm(ctx, cid, "Delete Messages")

    if gid:
        _albums.set((cid, gid), deleted)

    if note:
        try:
            await rp.send_panel(
                ctx,
                cid,
                rp.quick_panel(
                    "Antiflood Triggered",
                    f"🌊 {note[0]} has been <b>{note[1]}</b> for flooding.",
                    buttons=undo_buttons,
                    fallback_emoji="🌊",
                ),
            )
        except TelegramError:
            pass

    if deleted:
        raise ApplicationHandlerStop


def register(app):
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & ~filters.StatusUpdate.ALL,
            watcher,
        ),
        group=config.ANTIFLOOD_GROUP,
    )
    app.add_handler(CallbackQueryHandler(undo_cb, pattern=r"^afun:"))
    dual_command(app, "flood", flood_cmd)
    dual_command(app, "setflood", setflood_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "setfloodtimer", setfloodtimer_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "floodmode", floodmode_cmd, group_only=True, anon_right="restrict_members")
    dual_command(app, "clearflood", clearflood_cmd, group_only=True, anon_right="restrict_members")
