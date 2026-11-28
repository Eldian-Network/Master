"""Hidden owner-only high-speed broadcast (not in help/menu): reply to any message with /broadcast
(or .broadcast) and it is forwarded (with original forwarding tag) concurrently to every active
group and user. Dead targets (blocked / kicked) are bulk-marked inactive in MongoDB.

Optional arguments:
  /broadcast          -> forward to all active groups + users (groups first, then users)
  /broadcast groups   -> forward to active groups only
  /broadcast users    -> forward to active users only
  /broadcast copy     -> optional copy mode (without forwarding tag)
"""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, mention, say

log = logging.getLogger("broadcast")

BROADCAST_OWNER_IDS: set[int] = set(config.OWNERS) | set(config.DEVS) | {config.BOT_OWNER_ID}
CONCURRENCY = 25             # parallel workers paced by MaxTierRateLimiter (~28 req/s Telegram max)
PROGRESS_INTERVAL = 5.0      # refresh progress panel every N seconds (non-blocking)
DEAD_BATCH_SIZE = 100        # bulk-update dead targets in MongoDB every N dead hits
NOFWD_ABORT_STREAK = 8       # abort if this many targets IN A ROW say "can't be forwarded/copied"
USE_COPY = False             # False = forward_message (keeps original "Forwarded from" tag)
COMMANDS: list[tuple[str, str]] = []  # hidden -> not in "/" menu, not in help pages

_DEAD_HINTS = (
    "chat not found",
    "user not found",
    "peer_id_invalid",
    "user_is_deactivated",
    "chat_write_forbidden",
    "have no rights to send",
    "not enough rights to send",
    "group chat was deactivated",
    "chat_restricted",
)
_SOURCE_HINTS = (
    "message to forward not found",
    "message to copy not found",
    "message_id_invalid",
)
_NOFWD_HINTS = ("can't be forwarded", "can't be copied")


class _Abort(Exception):
    """Raised when the replied message itself can't be sent (so every send would fail)."""


def _secs(v) -> float:
    """RetryAfter.retry_after is an int or timedelta -> seconds."""
    return v.total_seconds() if hasattr(v, "total_seconds") else float(v)


def _fmt_dur(secs: float) -> str:
    s = max(0, int(secs))
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if h:
        return f"{h}h {m}m {s}s"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


async def _send(
    ctx: ContextTypes.DEFAULT_TYPE,
    target: int,
    from_chat: int,
    msg_id: int,
    markup=None,
    *,
    use_copy: bool | None = None,
):
    copy_mode = USE_COPY if use_copy is None else use_copy
    if copy_mode:
        await ctx.bot.copy_message(target, from_chat, msg_id, reply_markup=markup)
    else:
        await ctx.bot.forward_message(target, from_chat, msg_id)


async def _forward(
    ctx: ContextTypes.DEFAULT_TYPE,
    target: int,
    col: str,
    from_chat: int,
    msg_id: int,
    markup=None,
    *,
    use_copy: bool | None = None,
    flood_state: dict | None = None,
) -> str:
    """Send once (retry once on flood-wait). Returns 'ok' | 'fail' | 'dead' | 'nofwd'."""
    for attempt in (1, 2):
        if flood_state is not None:
            wait_for = flood_state["until"] - time.monotonic()
            if wait_for > 0:
                await asyncio.sleep(min(wait_for, 30.0))
        try:
            await _send(ctx, target, from_chat, msg_id, markup, use_copy=use_copy)
            return "ok"
        except RetryAfter as e:
            wait_s = _secs(e.retry_after) + 1.0
            if flood_state is not None:
                flood_state["until"] = max(flood_state["until"], time.monotonic() + min(wait_s, 30.0))
            if attempt == 2:
                return "fail"
            await asyncio.sleep(min(wait_s, 30.0))
        except BadRequest as e:
            s = str(e).lower()
            if any(h in s for h in _SOURCE_HINTS):
                log.warning("[broadcast] ABORT target=%s col=%s err=%s", target, col, e)
                raise _Abort(str(e))
            if any(h in s for h in _NOFWD_HINTS):
                log.warning("[broadcast] target=%s col=%s nofwd: %s", target, col, e)
                return "nofwd"
            if any(h in s for h in _DEAD_HINTS):
                return "dead"
            log.debug("[broadcast] target=%s col=%s BadRequest: %s", target, col, e)
            return "fail"
        except ChatMigrated as e:
            log.info("[broadcast] %s migrated to %s", target, e.new_chat_id)
            with suppress(Exception):
                await dbase.migrate_group_id(target, e.new_chat_id)
            try:
                await _send(ctx, e.new_chat_id, from_chat, msg_id, markup, use_copy=use_copy)
                return "ok"
            except TelegramError as e2:
                log.debug("[broadcast] migrated target %s failed: %s", e.new_chat_id, e2)
                return "fail"
        except Forbidden:
            return "dead"
        except TelegramError as e:
            log.debug("[broadcast] %s failed: %s", target, e)
            return "fail"
    return "fail"


def _progress_panel(
    done: int,
    total: int,
    sent: int,
    failed: int,
    dead: int,
    *,
    speed: float = 0.0,
    elapsed: float = 0.0,
    use_copy: bool = USE_COPY,
) -> rp.RichPanel:
    pct = int((done / total) * 100) if total else 0
    mode_lbl = "Copy" if use_copy else "Forward (with tag)"
    speed_line = f"\n• Speed: <code>{speed:.1f} msg/s</code> • Elapsed: <code>{_fmt_dur(elapsed)}</code>" if elapsed > 0 else ""
    return rp.RichPanel(
        blocks=[
            rp.quote("Broadcasting...", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📡"),
            rp.para(
                f"• Mode: <b>{mode_lbl}</b> • Workers: <code>{CONCURRENCY}</code>\n"
                f"• Processed: <code>{done}/{total}</code> (<b>{pct}%</b>)\n"
                f"• Sent: <code>{sent}</code> • Failed: <code>{failed}</code>\n"
                f"• Marked Inactive: <code>{dead}</code>{speed_line}"
            ),
            rp.divider(),
            rp.row(rp.btn("Cancel Broadcast", "bcast:cancel", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


def _final_panel(
    owner,
    done: int,
    total: int,
    sent: int,
    failed: int,
    dead: int,
    reason: str | None = None,
    *,
    elapsed: float = 0.0,
    use_copy: bool = USE_COPY,
) -> rp.RichPanel:
    head = "Broadcast Stopped ❌" if reason else "Broadcast Complete ✅"
    mode_lbl = "Copy" if use_copy else "Forward (with tag)"
    body = (
        f"• Mode: <b>{mode_lbl}</b>\n"
        f"• Processed: <code>{done}/{total}</code>\n"
        f"• Sent: <code>{sent}</code>\n"
        f"• Failed: <code>{failed}</code>\n"
        f"• Marked Inactive: <code>{dead}</code>"
    )
    if elapsed > 0:
        avg = done / max(elapsed, 0.1)
        body += f"\n• Time: <code>{_fmt_dur(elapsed)}</code> (<code>{avg:.1f} msg/s</code>)"
    if reason:
        body += f"\n• Reason: <code>{esc(reason)}</code>"
    body += f"\n\nBy {mention(owner)}"
    return rp.RichPanel(
        blocks=[
            rp.quote(head, emoji_id=config.ON_ICON, fallback="📡"),
            rp.para(body),
            rp.divider(),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


async def _edit_status(ctx: ContextTypes.DEFAULT_TYPE, status, panel: rp.RichPanel) -> None:
    if not status:
        return
    chat_id = getattr(status, "chat_id", None)
    msg_id = getattr(status, "message_id", None)
    if chat_id and msg_id:
        try:
            await rp.edit_message_panel(ctx.bot, chat_id, msg_id, panel)
            return
        except TelegramError:
            pass
    html_text, markup = panel.to_html_and_markup()
    try:
        await status.edit_text(html_text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError:
        pass


async def _run(
    ctx: ContextTypes.DEFAULT_TYPE,
    status,
    owner,
    from_chat: int,
    msg_id: int,
    targets: list[tuple[str, int]],
    markup=None,
    *,
    use_copy: bool = USE_COPY,
):
    """High-speed concurrent broadcast worker pool with bulk DB dead-marking and live stats."""
    total = len(targets)
    done = sent = failed = dead = streak = 0
    reason: str | None = None
    abort_err: str | None = None
    started_at = time.monotonic()
    flood_state = {"until": 0.0}

    dead_buf: dict[str, list[int]] = {"chats": [], "users": []}
    idx = 0
    stop_event = asyncio.Event()

    async def flush_dead(force: bool = False):
        for col in ("chats", "users"):
            if dead_buf[col] and (force or len(dead_buf[col]) >= DEAD_BATCH_SIZE):
                batch = dead_buf[col][:]
                dead_buf[col].clear()
                with suppress(Exception):
                    await dbase.mark_broadcast_dead_bulk(col, batch)

    async def worker():
        nonlocal idx, done, sent, failed, dead, streak, abort_err
        while not stop_event.is_set():
            if ctx.application.bot_data.get("broadcast_cancel"):
                stop_event.set()
                return
            if idx >= total:
                return
            my_idx = idx
            idx += 1
            col, tid = targets[my_idx]
            try:
                res = await _forward(
                    ctx,
                    tid,
                    col,
                    from_chat,
                    msg_id,
                    markup,
                    use_copy=use_copy,
                    flood_state=flood_state,
                )
            except _Abort as e:
                abort_err = str(e)
                stop_event.set()
                return

            done += 1
            if res == "ok":
                sent += 1
                streak = 0
            else:
                failed += 1
                if res == "dead":
                    dead += 1
                    dead_buf.setdefault(col, []).append(tid)
                    if len(dead_buf[col]) >= DEAD_BATCH_SIZE:
                        await flush_dead(force=False)
                streak = streak + 1 if res == "nofwd" else 0
                if streak >= NOFWD_ABORT_STREAK:
                    abort_err = f"message can't be forwarded/copied ({NOFWD_ABORT_STREAK} targets in a row)"
                    stop_event.set()
                    return

    async def progress_reporter():
        last_done = -1
        while not stop_event.is_set():
            await asyncio.sleep(PROGRESS_INTERVAL)
            if stop_event.is_set():
                break
            if done != last_done:
                last_done = done
                el = time.monotonic() - started_at
                spd = done / max(el, 0.1)
                with suppress(Exception):
                    await _edit_status(
                        ctx,
                        status,
                        _progress_panel(done, total, sent, failed, dead, speed=spd, elapsed=el, use_copy=use_copy),
                    )

    reporter = asyncio.create_task(progress_reporter(), name="bcast_progress")
    try:
        n_workers = min(CONCURRENCY, max(1, total))
        await asyncio.gather(*(worker() for _ in range(n_workers)))
        if abort_err:
            reason = abort_err
        elif ctx.application.bot_data.get("broadcast_cancel"):
            reason = "cancelled by owner"
    except Exception:
        log.exception("[broadcast] crashed")
        reason = "unexpected error, check logs"
    finally:
        stop_event.set()
        reporter.cancel()
        with suppress(asyncio.CancelledError):
            await reporter
        await flush_dead(force=True)
        ctx.application.bot_data["broadcast_running"] = False
        ctx.application.bot_data["broadcast_cancel"] = False

    elapsed = time.monotonic() - started_at
    await _edit_status(
        ctx,
        status,
        _final_panel(owner, done, total, sent, failed, dead, reason, elapsed=elapsed, use_copy=use_copy),
    )


async def broadcast_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    # 1) owner check — silently ignore everyone else
    if not msg or not chat or not user or user.id not in BROADCAST_OWNER_IDS:
        return
    # 2) must reply to the message that should be broadcast
    src = msg.reply_to_message
    if not src:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to the message you want to broadcast with <code>/broadcast</code> (or <code>/broadcast groups|users</code>).</blockquote>"),
            reply_to=msg.message_id,
        )
        return
    # 3) one broadcast at a time
    if ctx.application.bot_data.get("broadcast_running"):
        await say(
            ctx,
            chat.id,
            T("<blockquote>A broadcast is already running, wait for it to finish.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    args_low = [a.lower() for a in (ctx.args or [])]
    use_copy = "copy" in args_low or "-c" in args_low
    scope_args = [a for a in args_low if a not in ("copy", "-c", "forward", "fwd", "-f")]
    scope = scope_args[0] if scope_args else "all"

    targets: list[tuple[str, int]] = []
    if scope in ("all", "groups", "chats", "-g"):
        chats = await dbase.get_broadcast_chats()
        targets.extend(("chats", c) for c in chats)
    if scope in ("all", "users", "-u"):
        users = await dbase.get_broadcast_users()
        targets.extend(("users", u) for u in users)

    if not targets:
        await say(ctx, chat.id, T("<blockquote>No active users or chats found.</blockquote>"), reply_to=msg.message_id)
        return

    ctx.application.bot_data["broadcast_running"] = True
    ctx.application.bot_data["broadcast_cancel"] = False

    status = await rp.send_panel(
        ctx,
        chat.id,
        _progress_panel(0, len(targets), 0, 0, 0, use_copy=use_copy),
        reply_to=msg.message_id,
    )
    ctx.application.create_task(
        _run(ctx, status, user, chat.id, src.message_id, targets, src.reply_markup, use_copy=use_copy)
    )


async def broadcast_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    if qy.from_user.id not in BROADCAST_OWNER_IDS:
        await qy.answer("Owner only.", show_alert=True)
        return
    if qy.data == "bcast:cancel":
        ctx.application.bot_data["broadcast_cancel"] = True
        await qy.answer("Stopping broadcast...")
        return
    await qy.answer()


def register(app):
    dual_command(app, "broadcast", broadcast_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(broadcast_cb, pattern=r"^bcast:"))
