"""Guardian — anti-edit + anti-media defender with restart-safe delayed deletion."""
from __future__ import annotations

import asyncio
import html
import logging
import re
import time

from telegram import Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from common import (
    F,
    T,
    dual_command,
    get_real_group_owner_id,
    is_full_admin,
    is_group_owner,
    mention,
    resolve_target,
    say,
)

log = logging.getLogger("guardian")

BOT_OWNER_ID = config.BOT_OWNER_ID
ANON_ADMIN_ID = config.ANON_ADMIN_ID

HELP_TXT = (
    "<b>🛡 Guardian — Media &amp; Edit Defender</b>\n\n"
    "<b>Features Overview:</b>\n"
    "• Advanced Delayed Edited Message Deletion.\n"
    "• Delayed Media (Photo, Video, Voice, Audio, Doc, GIF, Sticker) Deletion.\n"
    "• Restart-safe deletion timers persisted in MongoDB.\n"
    "• Configurable independent timers per chat.\n"
    "• Permit System for trusted users (with Anonymous Admin verification).\n\n"
    "<b>Timer Commands:</b>\n"
    "• <code>.setdelay 5m</code> — delete <b>both</b> edits &amp; media after 5 min.\n"
    "• <code>.editdelay 5m</code> — delete <b>only edits</b> after 5 min (media stays).\n"
    "• <code>.mediadelay 5m</code> — delete <b>only media</b> after 5 min (edits stay).\n"
    "<i>(range → 1 minute to 6 hours; use <code>off</code> to disable)</i>\n\n"
    "<b>Permit &amp; Toggle Commands:</b>\n"
    "• <code>.permit</code> (reply, ID, or @username) — whitelist a user (owner only).\n"
    "• <code>.unpermit</code> (reply, ID, or @username) — remove a user (owner only).\n"
    "• <code>.permitlist</code> — view permitted users (owner only).\n"
    "• <code>.guard</code> / <code>.guard on</code> / <code>.guard off</code> — control Guardian."
)

COMMANDS = [
    ("setdelay", "Set deletion delay for both edits & media"),
    ("editdelay", "Set deletion delay for edits only"),
    ("mediadelay", "Set deletion delay for media only"),
    ("guard", "Enable, disable, or inspect Guardian"),
    ("permit", "Whitelist a user from Guardian"),
    ("unpermit", "Remove a user from the permit list"),
    ("permitlist", "Show permitted users"),
]

MIN_DELAY = 60
MAX_DELAY = 6 * 60 * 60
_DELAY_RE = re.compile(r"^(\d+)\s*([smh])$", re.IGNORECASE)
_NOTE_LIFETIME = 5
_OFF_WORDS = {"off", "0", "stop", "disable", "no"}

_cfg_cache: dict[int, tuple[float, dict | None]] = {}
_CACHE_TTL = 30
_GUARD_CACHE: dict[int, tuple[bool, float]] = {}
_GUARD_TTL = 120
# Track scheduled deletion tasks to avoid duplicate timers on repeated edits
_scheduled_tasks: dict[tuple[int, int], tuple[float, asyncio.Task]] = {}


def _parse_delay(arg: str) -> int | None:
    m = _DELAY_RE.match((arg or "").strip())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    mult = {"s": 1, "m": 60, "h": 3600}[unit]
    return n * mult


def _fmt_delay(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return "🔴 OFF"
    if seconds < 3600:
        return f"🟢 {seconds // 60} min"
    h = seconds // 3600
    m = (seconds % 3600) // 60
    return f"🟢 {h}h {m}m" if m else f"🟢 {h}h"


def _eff_delay(cfg: dict, key: str) -> int:
    v = cfg.get(key)
    if v is None:
        v = cfg.get("delay_seconds") or 0
    return int(v)


def _safe_name(user) -> str:
    if not user:
        return "Unknown"
    return html.escape(user.first_name or "User")


async def _cached_guardian_get(chat_id: int, use_cache: bool = True) -> dict | None:
    now = time.time()
    if use_cache:
        cached = _cfg_cache.get(chat_id)
        if cached and (now - cached[0]) < _CACHE_TTL:
            return cached[1]
    cfg = await dbase.guardian_get(chat_id)
    _cfg_cache[chat_id] = (now, cfg)
    return cfg


def invalidate_cache(chat_id: int) -> None:
    _cfg_cache.pop(chat_id, None)


async def is_user_permitted(chat_id: int, user_id: int, username: str | None = None) -> bool:
    """Return True if the user is whitelisted in Guardian's permit list for this chat."""
    cfg = await _cached_guardian_get(chat_id)
    if not cfg:
        return False
    for u in cfg.get("permitted_users", []):
        if u.get("id") and int(u["id"]) == user_id:
            return True
        u_name = str(u.get("name", ""))
        if u_name.startswith("@") and username and u_name.lower() == f"@{username.lower()}":
            return True
    return False


async def _bot_can_guard(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> bool:
    me = ctx.application.bot_data.get("me")
    bot_id = me.id if me else ctx.bot.id
    now = time.monotonic()
    cached = _GUARD_CACHE.get(chat_id)
    if cached and now - cached[1] < _GUARD_TTL:
        return cached[0]
    try:
        m = await ctx.bot.get_chat_member(chat_id, bot_id)
    except TelegramError as e:
        log.warning("[guardian] bot_can_guard check failed: %s", e)
        return cached[0] if cached else False
    ok = (
        m.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
        and (m.status == ChatMemberStatus.OWNER or bool(getattr(m, "can_delete_messages", False)))
    )
    _GUARD_CACHE[chat_id] = (ok, now)
    return ok


def _guard_status_panel(chat_id: int, cfg: dict) -> rp.RichPanel:
    enabled = bool(cfg.get("enabled"))
    state = "🟢 ON" if enabled else "🔴 OFF"
    edit_d = _fmt_delay(_eff_delay(cfg, "edit_delay_seconds"))
    media_d = _fmt_delay(_eff_delay(cfg, "media_delay_seconds"))
    perm_count = len(cfg.get("permitted_users") or [])
    toggle_label = "Disable Guardian" if enabled else "Enable Guardian"
    toggle_style = "danger" if enabled else "success"
    return rp.RichPanel(
        blocks=[
            rp.quote("Guardian — Anti-Edit & Anti-Media", emoji_id=config.HELP_EMOJI_IDS[0], fallback="🛡"),
            rp.para(
                f"Status: <b>{state}</b>\n"
                f"• Edits Deletion: {edit_d}\n"
                f"• Media Deletion: {media_d}\n"
                f"• Permitted Users: <b>{perm_count}</b>\n\n"
                f"Commands: <code>.setdelay 5m</code> • <code>.editdelay 5m</code> • <code>.mediadelay 5m</code>"
            ),
            rp.divider(),
            rp.row(
                rp.btn(toggle_label, f"guard:toggle:{chat_id}", style=toggle_style, icon=config.ON_ICON),
                rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
        ]
    )


# ─────────────────── DELAY COMMANDS ───────────────────
async def _apply_delay(ctx: ContextTypes.DEFAULT_TYPE, update: Update, mode: str) -> None:
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only full-power admins can use this.</blockquote>"), reply_to=msg.message_id)
        return
    if not await _bot_can_guard(ctx, chat.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Make me an admin with <b>Delete Messages</b> permission first.</blockquote>"), reply_to=msg.message_id)
        return

    usage = {
        "both": "<code>.setdelay 5m</code>",
        "edit": "<code>.editdelay 5m</code>",
        "media": "<code>.mediadelay 5m</code>",
    }[mode]

    if not ctx.args:
        await say(ctx, chat.id, T(f"<blockquote>Usage: {usage} — range 1m to 6h, or <code>off</code></blockquote>"), reply_to=msg.message_id)
        return

    arg = ctx.args[0].lower().strip()
    if arg in _OFF_WORDS:
        delay = 0
    else:
        delay = _parse_delay(arg)
        if delay is None or delay < MIN_DELAY or delay > MAX_DELAY:
            await say(ctx, chat.id, T("<blockquote>❌ Invalid delay — use <code>1m</code> to <code>6h</code> or <code>off</code></blockquote>"), reply_to=msg.message_id)
            return

    cfg = await _cached_guardian_get(chat.id, use_cache=False) or {}
    cur_edit = _eff_delay(cfg, "edit_delay_seconds")
    cur_media = _eff_delay(cfg, "media_delay_seconds")

    if mode == "both":
        if delay == 0:
            await dbase.guardian_set(
                chat.id,
                edit_delay_seconds=0,
                media_delay_seconds=0,
                delay_seconds=0,
                enabled=False,
            )
            invalidate_cache(chat.id)
            await say(ctx, chat.id, T("<blockquote>✅ Guardian turned <b>OFF</b> — neither edits nor media will be deleted.</blockquote>"), reply_to=msg.message_id)
        else:
            await dbase.guardian_set(
                chat.id,
                edit_delay_seconds=delay,
                media_delay_seconds=delay,
                delay_seconds=delay,
                enabled=True,
            )
            invalidate_cache(chat.id)
            log.info("[guardian] setdelay both=%ds for chat %s", delay, chat.id)
            await say(
                ctx,
                chat.id,
                T(f"<blockquote>✅ Guardian active — <b>both edits &amp; media</b> will be deleted after <b>{_fmt_delay(delay).replace('🟢 ', '')}</b>.</blockquote>"),
                reply_to=msg.message_id,
            )
    elif mode == "edit":
        new_enabled = (delay > 0) or (cur_media > 0)
        await dbase.guardian_set(chat.id, edit_delay_seconds=delay, enabled=new_enabled)
        invalidate_cache(chat.id)
        if delay == 0:
            await say(ctx, chat.id, T("<blockquote>✅ Edit deletion turned <b>OFF</b>.</blockquote>"), reply_to=msg.message_id)
        else:
            log.info("[guardian] editdelay=%ds for chat %s", delay, chat.id)
            await say(
                ctx,
                chat.id,
                T(f"<blockquote>✅ Edit deletion <b>ON</b> — edits deleted after <b>{_fmt_delay(delay).replace('🟢 ', '')}</b>. Media untouched.</blockquote>"),
                reply_to=msg.message_id,
            )
    elif mode == "media":
        new_enabled = (delay > 0) or (cur_edit > 0)
        await dbase.guardian_set(chat.id, media_delay_seconds=delay, enabled=new_enabled)
        invalidate_cache(chat.id)
        if delay == 0:
            await say(ctx, chat.id, T("<blockquote>✅ Media deletion turned <b>OFF</b>.</blockquote>"), reply_to=msg.message_id)
        else:
            log.info("[guardian] mediadelay=%ds for chat %s", delay, chat.id)
            await say(
                ctx,
                chat.id,
                T(f"<blockquote>✅ Media deletion <b>ON</b> — media deleted after <b>{_fmt_delay(delay).replace('🟢 ', '')}</b>. Edits untouched.</blockquote>"),
                reply_to=msg.message_id,
            )


async def setdelay_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _apply_delay(ctx, update, "both")


async def editdelay_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _apply_delay(ctx, update, "edit")


async def mediadelay_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _apply_delay(ctx, update, "media")


async def guard_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only full-power admins can use this.</blockquote>"), reply_to=msg.message_id)
        return
    arg = (ctx.args[0].lower() if ctx.args else "")
    cfg = await _cached_guardian_get(chat.id, use_cache=False) or {}
    if arg not in ("on", "off"):
        await rp.send_panel(ctx, chat.id, _guard_status_panel(chat.id, cfg), reply_to=msg.message_id)
        return
    enabled = arg == "on"
    await dbase.guardian_set(chat.id, enabled=enabled)
    invalidate_cache(chat.id)
    await say(ctx, chat.id, T(f"<blockquote>✅ Guardian turned <b>{'ON' if enabled else 'OFF'}</b>.</blockquote>"), reply_to=msg.message_id)


async def guard_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    parts = query.data.split(":")
    if len(parts) != 3 or parts[1] != "toggle":
        await query.answer()
        return
    chat_id = int(parts[2])
    if not await is_full_admin(ctx, chat_id, query.from_user.id):
        await query.answer("Only full-power admins can toggle Guardian.", show_alert=True)
        return
    cfg = await _cached_guardian_get(chat_id, use_cache=False) or {}
    new_enabled = not bool(cfg.get("enabled"))
    await dbase.guardian_set(chat_id, enabled=new_enabled)
    invalidate_cache(chat_id)
    cfg["enabled"] = new_enabled
    await rp.edit_panel(query, _guard_status_panel(chat_id, cfg))
    await query.answer(f"Guardian {'ON' if new_enabled else 'OFF'}")


# ─────────────────── PERMIT COMMANDS ───────────────────
async def permit_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if user.id == ANON_ADMIN_ID:
        target, _ = await resolve_target(update, ctx)
        if not target:
            await say(ctx, chat.id, T("<blockquote>❌ Invalid format or no target. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
            return
        target_name = html.escape(target.first_name or "User")[:32]
        panel = rp.quick_panel(
            "Anonymous Admin Detected",
            "Only the real group owner can approve permits. Tap the button below to verify.",
            buttons=[
                rp.row(
                    rp.btn(
                        "🟢 prove owner",
                        f"anonperm|{chat.id}|{target.id}|{target_name}",
                        style="success",
                        icon=config.MAIN_OWNER_EMOJI_ID,
                    )
                )
            ],
            fallback_emoji="⚠️",
        )
        await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)
        return

    if not await is_group_owner(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only the <b>group owner</b> or <b>bot owner</b> can use this.</blockquote>"), reply_to=msg.message_id)
        return

    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>❌ Invalid format or no target. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
        return

    target_name = html.escape(target.first_name or "User")
    await dbase.guardian_permit_add(chat.id, target.id, target_name)
    invalidate_cache(chat.id)
    await say(
        ctx,
        chat.id,
        T(f"<blockquote>✅ {mention(target.id, target.first_name)} is now <b>permitted</b> — their edits/media won't be deleted.</blockquote>"),
        reply_to=msg.message_id,
    )


async def unpermit_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if user.id == ANON_ADMIN_ID:
        target, _ = await resolve_target(update, ctx)
        if not target:
            await say(ctx, chat.id, T("<blockquote>❌ Invalid format or no target. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
            return
        target_name = html.escape(target.first_name or "User")[:32]
        panel = rp.quick_panel(
            "Anonymous Admin Detected",
            "Only the real group owner can remove permits. Tap the button below to verify.",
            buttons=[
                rp.row(
                    rp.btn(
                        "🟢 prove owner",
                        f"anonunperm|{chat.id}|{target.id}|{target_name}",
                        style="success",
                        icon=config.MAIN_OWNER_EMOJI_ID,
                    )
                )
            ],
            fallback_emoji="⚠️",
        )
        await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)
        return

    if not await is_group_owner(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only the <b>group owner</b> or <b>bot owner</b> can use this.</blockquote>"), reply_to=msg.message_id)
        return

    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>❌ Invalid format or no target. Reply, ID, or @username.</blockquote>"), reply_to=msg.message_id)
        return

    target_name = html.escape(target.first_name or "User")
    removed = await dbase.guardian_permit_remove(chat.id, target.id)
    invalidate_cache(chat.id)
    txt = (
        f"<blockquote>✅ <b>{target_name}</b> is no longer permitted.</blockquote>"
        if removed
        else f"<blockquote>ℹ️ <b>{target_name}</b> wasn't in the permit list.</blockquote>"
    )
    await say(ctx, chat.id, T(txt), reply_to=msg.message_id)


async def permitlist_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    if user.id == ANON_ADMIN_ID:
        panel = rp.quick_panel(
            "Anonymous Admin Detected",
            "Only the real group owner can view the permit list. Tap to verify.",
            buttons=[
                rp.row(
                    rp.btn(
                        "🟢 prove owner",
                        f"anonlist|{chat.id}",
                        style="success",
                        icon=config.MAIN_OWNER_EMOJI_ID,
                    )
                )
            ],
            fallback_emoji="⚠️",
        )
        await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)
        return

    if not await is_group_owner(ctx, chat.id, user.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Only the <b>group owner</b> or <b>bot owner</b> can use this.</blockquote>"), reply_to=msg.message_id)
        return

    cfg = await _cached_guardian_get(chat.id, use_cache=False) or {}
    users = cfg.get("permitted_users", [])
    if not users:
        await say(ctx, chat.id, T("<blockquote>No permitted users in this chat.</blockquote>"), reply_to=msg.message_id)
        return
    lines = [f"{i}. {html.escape(str(u.get('name', 'Unknown')))} — <code>{u.get('id', 'N/A')}</code>" for i, u in enumerate(users, 1)]
    panel = rp.quick_panel(
        "Permitted Users",
        "\n".join(lines),
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        fallback_emoji="🛡",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def anon_verify_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query or not query.data:
        return
    data = query.data.split("|")
    action = data[0]
    chat_id = int(data[1])
    real_owner_id = await get_real_group_owner_id(ctx, chat_id)
    if query.from_user.id != real_owner_id and query.from_user.id not in config.OWNERS:
        await query.answer("❌ Only the real group owner can approve this!", show_alert=True)
        return
    await query.answer()

    if action == "anonperm":
        target_id = int(data[2])
        target_name = data[3]
        await dbase.guardian_permit_add(chat_id, target_id, target_name)
        invalidate_cache(chat_id)
        panel = rp.quick_panel(
            "Permit Approved",
            f"✅ Approved by owner. {mention(target_id, target_name)} is now <b>permitted</b>.",
            fallback_emoji="🛡",
        )
        await rp.edit_panel(query, panel)
    elif action == "anonunperm":
        target_id = int(data[2]) if data[2] != "0" else None
        target_name = data[3] if len(data) > 3 else ""
        removed = await dbase.guardian_permit_remove(chat_id, target_id) if target_id else False
        invalidate_cache(chat_id)
        body = (
            f"✅ Approved by owner. <b>{html.escape(target_name or str(target_id))}</b> is no longer permitted."
            if removed
            else f"ℹ️ Approved by owner. <b>{html.escape(target_name or str(target_id))}</b> wasn't in the list."
        )
        await rp.edit_panel(query, rp.quick_panel("Permit Updated", body, fallback_emoji="🛡"))
    elif action == "anonlist":
        cfg = await _cached_guardian_get(chat_id, use_cache=False) or {}
        users = cfg.get("permitted_users", [])
        if not users:
            await rp.edit_panel(query, rp.quick_panel("Permitted Users", "No permitted users in this chat.", fallback_emoji="🛡"))
            return
        lines = [f"{i}. {html.escape(str(u.get('name', 'Unknown')))} — <code>{u.get('id', 'N/A')}</code>" for i, u in enumerate(users, 1)]
        await rp.edit_panel(
            query,
            rp.quick_panel(
                "Permitted Users",
                "\n".join(lines),
                buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
                fallback_emoji="🛡",
            ),
        )


# ─────────────────── DELAYED DELETION ENGINE ───────────────────
def _msg_has_media(msg) -> bool:
    return bool(
        msg.photo
        or msg.video
        or msg.video_note
        or msg.voice
        or msg.audio
        or msg.document
        or msg.animation
        or msg.sticker
    )


async def _delete_after(bot, chat_id: int, message_id: int, delay: float, note_text: str):
    key = (chat_id, message_id)
    log.info("[guardian] ⏳ scheduled delete msg=%s chat=%s in %.1fs", message_id, chat_id, delay)
    try:
        if delay > 0:
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return

    try:
        deleted = False
        for attempt in range(4):
            try:
                await bot.delete_message(chat_id, message_id)
                log.info("[guardian] ✅ deleted msg %s in chat %s", message_id, chat_id)
                deleted = True
                break
            except RetryAfter as e:
                await asyncio.sleep(float(getattr(e, "retry_after", 2)) + 1)
            except (TimedOut, NetworkError) as e:
                log.warning("[guardian] delete retry %d for msg %s: %s", attempt + 1, message_id, e)
                await asyncio.sleep(2 * (attempt + 1))
            except TelegramError as e:
                err = str(e).lower()
                if "message to delete not found" in err or "message can't be deleted" in err:
                    log.info("[guardian] msg %s already gone", message_id)
                    return
                log.warning("[guardian] ❌ delete failed for msg %s: %s", message_id, e)
                return
            except Exception as e:
                log.error("[guardian] unexpected delete error for %s: %s", message_id, e)
                return

        if not deleted or not note_text:
            return

        try:
            note = await bot.send_message(chat_id, T(note_text), parse_mode="HTML")
            await asyncio.sleep(_NOTE_LIFETIME)
            try:
                await bot.delete_message(chat_id, note.message_id)
            except TelegramError:
                pass
        except TelegramError as e:
            log.warning("[guardian] note failed: %s", e)
    finally:
        _scheduled_tasks.pop(key, None)
        try:
            await dbase.schedule_deletion_remove(chat_id, message_id)
        except Exception:
            pass


async def _schedule_delete(bot, chat_id: int, message_id: int, delay: float, note_text: str):
    key = (chat_id, message_id)
    delete_at = time.time() + max(0.0, delay)
    existing = _scheduled_tasks.get(key)
    if existing:
        existing_at, existing_task = existing
        # Keep whichever deletion deadline is sooner
        if existing_at <= delete_at and not existing_task.done():
            return
        existing_task.cancel()

    try:
        await dbase.schedule_deletion_add(chat_id, message_id, delete_at, note_text)
    except Exception as e:
        log.debug("[guardian] persist scheduled delete failed: %s", e)

    task = asyncio.create_task(_delete_after(bot, chat_id, message_id, delay, note_text))
    _scheduled_tasks[key] = (delete_at, task)


async def restore_pending_deletions(app) -> int:
    """Resume any persisted delayed deletions after bot restart."""
    pending = await dbase.schedule_deletion_list_pending()
    now = time.time()
    count = 0
    for item in pending:
        chat_id = int(item["chat_id"])
        message_id = int(item["message_id"])
        delete_at = float(item.get("delete_at", now))
        note_text = item.get("note_text", "")
        remaining = max(0.0, delete_at - now)
        # Skip messages older than 48 hours (Telegram disallows bot deletion past 48h)
        if now - delete_at > 48 * 3600:
            await dbase.schedule_deletion_remove(chat_id, message_id)
            continue
        task = asyncio.create_task(_delete_after(app.bot, chat_id, message_id, remaining, note_text))
        _scheduled_tasks[(chat_id, message_id)] = (delete_at, task)
        count += 1
    if count:
        log.info("[guardian] restored %d pending delayed deletions", count)
    return count


async def _get_guard_delay(
    ctx: ContextTypes.DEFAULT_TYPE, chat, user, is_edit: bool, is_media: bool
) -> int:
    if not chat or chat.type == ChatType.PRIVATE:
        return 0
    me = ctx.application.bot_data.get("me")
    if me and user and user.id == me.id:
        return 0
    if not user or user.is_bot:
        return 0

    cfg = await _cached_guardian_get(chat.id)
    if not cfg or not cfg.get("enabled"):
        return 0

    edit_delay = _eff_delay(cfg, "edit_delay_seconds")
    media_delay = _eff_delay(cfg, "media_delay_seconds")

    if await is_user_permitted(chat.id, user.id, user.username):
        return 0

    if not await _bot_can_guard(ctx, chat.id):
        return 0

    applicable = []
    if is_edit and edit_delay >= MIN_DELAY:
        applicable.append(edit_delay)
    if is_media and media_delay >= MIN_DELAY:
        applicable.append(media_delay)

    return min(applicable) if applicable else 0


async def _guardian_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    try:
        msg = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if not msg or not chat or not user:
            return
        if chat.type == ChatType.PRIVATE or user.is_bot:
            return

        is_edit = bool(msg.edit_date)
        is_media = _msg_has_media(msg)
        if not is_edit and not is_media:
            return

        delay = await _get_guard_delay(ctx, chat, user, is_edit, is_media)
        if not delay:
            return

        note = ""
        if is_edit:
            note = f"<blockquote>🗑️ {F(_safe_name(user))}'s <b>edited message</b> was deleted.</blockquote>"

        await _schedule_delete(ctx.bot, chat.id, msg.message_id, delay, note)
    except Exception as e:
        log.exception("[guardian] watcher error: %s", e)


def register(app):
    dual_command(app, "setdelay", setdelay_cmd)
    dual_command(app, "editdelay", editdelay_cmd)
    dual_command(app, "mediadelay", mediadelay_cmd)
    dual_command(app, "guard", guard_cmd)
    dual_command(app, "permit", permit_cmd)
    dual_command(app, "unpermit", unpermit_cmd)
    dual_command(app, "permitlist", permitlist_cmd)
    app.add_handler(CallbackQueryHandler(anon_verify_callback, pattern=r"^anon(perm|unperm|list)\|"))
    app.add_handler(CallbackQueryHandler(guard_cb, pattern=r"^guard:"))
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.ALL, _guardian_watcher),
        group=config.GUARDIAN_GROUP,
    )
