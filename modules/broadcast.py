"""Hidden owner-only high-speed broadcast (not in help/menu): reply to any message with /broadcast
(or .broadcast) to open an interactive Rich Panel selector:
  • Groups Only
  • Users Only
  • Both (Groups + Users)

Forwards with the original forwarding tag by default (pass `/broadcast copy` to copy without tag),
runs with a dedicated low-priority pacer so normal bot commands stay fast, and permanently deletes
inactive/dead users & groups from the active MongoDB collections.
"""
from __future__ import annotations

import asyncio
import logging
import random
import secrets
import time
from collections import OrderedDict
from contextlib import suppress

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, mention, say

log = logging.getLogger("broadcast")

BROADCAST_OWNER_IDS: set[int] = set(config.OWNERS) | set(config.DEVS) | {config.BOT_OWNER_ID}
CONCURRENCY = 16             # max worker pool (groups use 12, users use 16)
GROUP_CONCURRENCY = 12       # Telegram supergroup forwardMessage has strict anti-spam burst limits
BROADCAST_RATE = 10.0        # safe sustained forwardMessage pace for groups/all (auto-tunes up to 14.0/s)
BROADCAST_MAX_RATE = 14.0
BROADCAST_USER_RATE = 20.0   # distinct private DMs allow higher throughput (auto-tunes up to 25.0/s)
BROADCAST_USER_MAX_RATE = 25.0
BROADCAST_MIN_RATE = 3.0     # adaptive floor during heavy Telegram 429 throttling
PROGRESS_INTERVAL = 20.0     # refresh status panel every 20s (max 3 edits/min -> zero edit flood bans)
DEAD_BATCH_SIZE = 100        # bulk-delete dead targets from DB every N dead hits
NOFWD_ABORT_STREAK = 8       # abort ONLY if sent == 0 and this many targets IN A ROW say can't be forwarded
MAX_SEND_ATTEMPTS = 4        # retry transient RetryAfter / TimedOut / NetworkError cleanly
USE_COPY = False             # False = forward_message (keeps original "Forwarded from" tag)
COMMANDS: list[tuple[str, str]] = []  # hidden -> not in "/" menu, not in help pages

_PENDING: OrderedDict[str, dict] = OrderedDict()
_BCAST_START_LOCK = asyncio.Lock()

_DEAD_HINTS = (
    "chat not found",
    "user not found",
    "peer_id_invalid",
    "user_is_deactivated",
    "chat_write_forbidden",
    "have no rights to send",
    "not enough rights to send",
    "need administrator rights",
    "group chat was deactivated",
    "chat_restricted",
    "channel_private",
    "topic_closed",
)
_SOURCE_HINTS = (
    "message to forward not found",
    "message to copy not found",
    "message_id_invalid",
)
_NOFWD_HINTS = ("can't be forwarded", "can't be copied")


class _Abort(Exception):
    """Raised when the replied message itself can't be sent (so every send would fail)."""


class _BroadcastPacer:
    """Ceiling-tracking AIMD slot-reservation pacer with full flood-wait obedience & single-probe resume.

    - NEVER caps `pause_until` below Telegram's `retry_after`: waits the FULL cooldown silently
      (interruptible anytime by `/stopbcast`) so a 429 NEVER snowballs into an hour-long ban.
    - Tracks `max_rate` ceiling: whenever a 429 occurs at rate R, lowers the ceiling to 0.85 * R so
      the broadcast never repeatedly ramps back into the same flood wall.
    - Single-probe resume: after a flood pause ends, holds other workers behind a gate until ONE
      probe request succeeds, preventing multi-worker 429 volleys.
    """

    def __init__(self, start_rate: float = BROADCAST_RATE, max_rate: float = BROADCAST_MAX_RATE):
        self.rate = float(start_rate)
        self.max_rate = float(max_rate)
        self._next_slot = time.monotonic()
        self.pause_until = 0.0
        self.flood_events = 0
        self._last_flood_at = 0.0
        self._clean_streak = 0
        self._need_probe = False
        self._probe_in_flight = False
        self._lock = asyncio.Lock()

    async def on_flood(self, wait_secs: float) -> None:
        """Obey full RetryAfter cooldown, lower rate & ceiling once per wave, and arm single-probe resume."""
        async with self._lock:
            now = time.monotonic()
            # Obey Telegram's FULL retry_after (+ 2.5s safety margin) — never wake up early!
            full_wait = max(1.0, float(wait_secs)) + 2.5
            pause_target = now + full_wait
            self.pause_until = max(self.pause_until, pause_target)
            self._next_slot = max(self._next_slot, self.pause_until)
            self._clean_streak = 0
            self._need_probe = True
            self._probe_in_flight = False

            # Deduplicate simultaneous 429s from in-flight workers within a 5s wave
            if (now - self._last_flood_at) >= 5.0:
                self._last_flood_at = now
                self.flood_events += 1
                old_rate = self.rate
                # Drop ceiling below the rate that triggered 429 so we don't keep slamming into it
                self.max_rate = max(BROADCAST_MIN_RATE, min(self.max_rate, round(old_rate * 0.85, 2)))
                factor = 0.65 if wait_secs >= 30.0 else 0.78
                self.rate = max(BROADCAST_MIN_RATE, min(self.max_rate, round(old_rate * factor, 2)))
                log.warning(
                    "[broadcast] flood-wait %.0fs -> silent pause until clear, pace=%.1f/s ceiling=%.1f/s (events=%d)",
                    wait_secs,
                    self.rate,
                    self.max_rate,
                    self.flood_events,
                )

    async def on_success(self) -> None:
        async with self._lock:
            if self._probe_in_flight or self._need_probe:
                self._probe_in_flight = False
                self._need_probe = False
                self._next_slot = time.monotonic()
            self._clean_streak += 1
            if self._clean_streak >= 200 and self.rate < self.max_rate:
                self._clean_streak = 0
                self.rate = min(self.max_rate, round(self.rate + 0.3, 2))

    async def on_probe_non_flood_done(self) -> None:
        """Release the single-probe gate if the probe finished with a non-429 outcome (e.g. Forbidden)."""
        async with self._lock:
            if self._probe_in_flight:
                self._probe_in_flight = False
                self._need_probe = False
                self._next_slot = time.monotonic()

    async def acquire(self, stop_event: asyncio.Event | None = None) -> tuple[bool, bool]:
        """Reserve an exact send slot. Returns `(ok, is_probe)` — `ok=False` means cancelled."""
        while True:
            if stop_event is not None and stop_event.is_set():
                return False, False
            is_probe = False
            async with self._lock:
                now = time.monotonic()
                if self.pause_until > now:
                    wait = self.pause_until - now
                    reserved = False
                elif self._need_probe:
                    if not self._probe_in_flight:
                        self._probe_in_flight = True
                        return True, True
                    # Another worker is probing Telegram — wait briefly before checking again
                    wait = 0.5
                    reserved = False
                else:
                    interval = 1.0 / max(self.rate, 0.5)
                    slot = max(now, self._next_slot)
                    self._next_slot = slot + interval
                    wait = slot - now
                    reserved = True
            if wait <= 0:
                return True, is_probe
            # Sleep in interruptible slices (up to 15s) so /stopbcast cancels instantly even during long pauses
            if await _sleep_or_stop(stop_event, min(wait, 15.0)):
                return False, False
            if reserved:
                now2 = time.monotonic()
                if self.pause_until <= now2 and not self._need_probe:
                    return True, False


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


def _scope_label(scope: str) -> str:
    if scope in ("groups", "chats", "-g"):
        return "Groups Only"
    if scope in ("users", "-u"):
        return "Users Only"
    return "Groups + Users"


def _new_pending(info: dict) -> str:
    tok = secrets.token_hex(4)
    _PENDING[tok] = info
    while len(_PENDING) > 200:
        _PENDING.popitem(last=False)
    return tok


def _select_scope_panel(
    tok: str,
    groups_cnt: int,
    users_cnt: int,
    *,
    use_copy: bool = USE_COPY,
) -> rp.RichPanel:
    mode_lbl = "Copy (no tag)" if use_copy else "Forward (with tag)"
    total = groups_cnt + users_cnt
    return rp.RichPanel(
        blocks=[
            rp.quote("Broadcast Target Selector", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📡"),
            rp.para(
                f"• <b>Mode:</b> {mode_lbl}\n"
                f"• <b>Groups:</b> <code>{groups_cnt:,}</code>\n"
                f"• <b>Users:</b> <code>{users_cnt:,}</code>\n"
                f"• <b>Total:</b> <code>{total:,}</code>\n\n"
                f"Choose where to broadcast this message.\n"
                f"Inactive/blocked users &amp; groups will be <b>removed from DB</b> automatically."
            ),
            rp.divider(),
            rp.row(
                rp.btn(f"Groups Only ({groups_cnt:,})", f"bcast:go:{tok}:groups", style="primary", icon=config.PREMIUM_EMOJIS["🌐"]),
                rp.btn(f"Users Only ({users_cnt:,})", f"bcast:go:{tok}:users", style="primary", icon=config.PREMIUM_EMOJIS["👤"]),
            ),
            rp.row(
                rp.btn(f"Both ({total:,})", f"bcast:go:{tok}:all", style="success", icon=config.PREMIUM_EMOJIS["⚡"]),
            ),
            rp.row(
                rp.btn("Cancel", f"bcast:abort:{tok}", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
            rp.footer(),
        ]
    )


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
    rl_args = {"low_priority": True}
    if copy_mode:
        await ctx.bot.copy_message(target, from_chat, msg_id, reply_markup=markup, rate_limit_args=rl_args)
    else:
        await ctx.bot.forward_message(target, from_chat, msg_id, rate_limit_args=rl_args)


async def _sleep_or_stop(stop_event: asyncio.Event | None, secs: float) -> bool:
    """Sleep up to `secs`, returning True immediately if `stop_event` is triggered."""
    if secs <= 0:
        return bool(stop_event and stop_event.is_set())
    if stop_event is None:
        await asyncio.sleep(secs)
        return False
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=secs)
        return True
    except asyncio.TimeoutError:
        return stop_event.is_set()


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
    pacer: _BroadcastPacer | None = None,
    stop_event: asyncio.Event | None = None,
) -> str:
    """Send with full error & flood-wait management. Returns 'ok' | 'fail' | 'dead' | 'nofwd' | 'cancelled'."""
    for attempt in range(1, MAX_SEND_ATTEMPTS + 1):
        if stop_event is not None and stop_event.is_set():
            return "cancelled"
        is_probe = False
        if pacer is not None:
            ok, is_probe = await pacer.acquire(stop_event)
            if not ok:
                return "cancelled"
        elif flood_state is not None:
            while True:
                wait_for = flood_state["until"] - time.monotonic()
                if wait_for <= 0:
                    break
                if await _sleep_or_stop(stop_event, min(wait_for, 15.0)):
                    return "cancelled"
        try:
            await _send(ctx, target, from_chat, msg_id, markup, use_copy=use_copy)
            if pacer is not None:
                await pacer.on_success()
            return "ok"
        except RetryAfter as e:
            wait_s = _secs(e.retry_after)
            if pacer is not None:
                await pacer.on_flood(wait_s)
            if flood_state is not None:
                flood_state["until"] = max(flood_state["until"], time.monotonic() + wait_s + 2.5)
            if attempt >= MAX_SEND_ATTEMPTS:
                return "fail"
            # Loop back — pacer.acquire() will sleep the FULL retry_after silently and retry this target!
            continue
        except (TimedOut, NetworkError) as e:
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
            if attempt >= MAX_SEND_ATTEMPTS:
                log.debug("[broadcast] target=%s network fail after %d tries: %s", target, attempt, e)
                return "fail"
            backoff = min(6.0, (0.5 * (2 ** (attempt - 1))) + random.uniform(0.1, 0.35))
            if await _sleep_or_stop(stop_event, backoff):
                return "cancelled"
        except BadRequest as e:
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
            s = str(e).lower()
            if any(h in s for h in _SOURCE_HINTS):
                log.warning("[broadcast] ABORT target=%s col=%s err=%s", target, col, e)
                raise _Abort(str(e))
            if any(h in s for h in _NOFWD_HINTS):
                log.debug("[broadcast] target=%s col=%s nofwd: %s", target, col, e)
                return "nofwd"
            if any(h in s for h in _DEAD_HINTS):
                return "dead"
            log.debug("[broadcast] target=%s col=%s BadRequest: %s", target, col, e)
            return "fail"
        except ChatMigrated as e:
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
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
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
            return "dead"
        except TelegramError as e:
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
            log.debug("[broadcast] %s failed: %s", target, e)
            return "fail"
        except Exception as e:
            if is_probe and pacer is not None:
                await pacer.on_probe_non_flood_done()
            log.debug("[broadcast] unexpected error for %s: %r", target, e)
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
    scope: str = "all",
    pace: float | None = None,
    floods: int = 0,
    pause_left: float = 0.0,
) -> rp.RichPanel:
    pct = int((done / total) * 100) if total else 0
    mode_lbl = "Copy" if use_copy else "Forward (with tag)"
    extra_lines = ""
    if pause_left > 1.0:
        extra_lines += f"\n• ⏸ <b>Flood-Wait Pause:</b> resuming in <code>{_fmt_dur(pause_left)}</code>"
    if elapsed > 0:
        eta_str = _fmt_dur((total - done) / max(speed, 0.1)) if total > done and speed > 0 else "0s"
        pace_str = f" • Pace: <code>{pace:.1f}/s</code>" if pace is not None else ""
        flood_str = f" • 429s: <code>{floods}</code>" if floods else ""
        extra_lines += (
            f"\n• Speed: <code>{speed:.1f} msg/s</code>{pace_str}{flood_str}"
            f"\n• Elapsed: <code>{_fmt_dur(elapsed)}</code> • ETA: <code>~{eta_str}</code>"
        )
    workers = CONCURRENCY if scope == "users" else GROUP_CONCURRENCY
    return rp.RichPanel(
        blocks=[
            rp.quote(f"Broadcasting — {_scope_label(scope)}", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📡"),
            rp.para(
                f"• Mode: <b>{mode_lbl}</b> • Workers: <code>{workers}</code>\n"
                f"• Processed: <code>{done:,}/{total:,}</code> (<b>{pct}%</b>)\n"
                f"• Sent: <code>{sent:,}</code> • Failed: <code>{failed:,}</code>\n"
                f"• Removed Inactive: <code>{dead:,}</code>{extra_lines}\n"
                f"• Fallback Stop: <code>/stopbcast</code>"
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
    scope: str = "all",
    removed_total: int | None = None,
) -> rp.RichPanel:
    head = "Broadcast Stopped ❌" if reason else "Broadcast Complete ✅"
    mode_lbl = "Copy" if use_copy else "Forward (with tag)"
    rm_cnt = dead if removed_total is None else removed_total
    body = (
        f"• Scope: <b>{_scope_label(scope)}</b> • Mode: <b>{mode_lbl}</b>\n"
        f"• Processed: <code>{done:,}/{total:,}</code>\n"
        f"• Sent: <code>{sent:,}</code>\n"
        f"• Failed: <code>{failed:,}</code>\n"
        f"• Removed from DB: <code>{rm_cnt:,}</code>"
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
        with suppress(TelegramError):
            await rp.edit_message_panel(ctx.bot, chat_id, msg_id, panel)
        return
    html_text, markup = panel.to_html_and_markup()
    with suppress(TelegramError):
        await status.edit_text(html_text, parse_mode=ParseMode.HTML, reply_markup=markup)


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
    scope: str = "all",
):
    """High-speed paced concurrent broadcast worker pool that permanently removes dead targets from DB."""
    total = len(targets)
    done = sent = failed = dead = removed_db = streak = 0
    reason: str | None = None
    abort_err: str | None = None
    started_at = time.monotonic()
    flood_state = {"until": 0.0}
    start_rate = BROADCAST_USER_RATE if scope == "users" else BROADCAST_RATE
    max_rate = BROADCAST_USER_MAX_RATE if scope == "users" else BROADCAST_MAX_RATE
    pacer = _BroadcastPacer(start_rate, max_rate)

    dead_buf: dict[str, list[int]] = {"chats": [], "users": []}
    idx = 0
    stop_event = asyncio.Event()
    ctx.application.bot_data["broadcast_stop_event"] = stop_event

    async def flush_dead(force: bool = False):
        nonlocal removed_db
        for col in ("chats", "users"):
            if dead_buf[col] and (force or len(dead_buf[col]) >= DEAD_BATCH_SIZE):
                batch = dead_buf[col][:]
                dead_buf[col].clear()
                with suppress(Exception):
                    removed_db += await dbase.remove_broadcast_dead_bulk(col, batch)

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
                    pacer=pacer,
                    stop_event=stop_event,
                )
            except _Abort as e:
                abort_err = str(e)
                stop_event.set()
                return

            if res == "cancelled":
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
                if sent == 0 and streak >= NOFWD_ABORT_STREAK:
                    abort_err = f"message can't be forwarded/copied ({NOFWD_ABORT_STREAK} targets in a row)"
                    stop_event.set()
                    return

    async def progress_reporter():
        last_done = -1
        last_paused = False
        while not stop_event.is_set():
            if await _sleep_or_stop(stop_event, PROGRESS_INTERVAL):
                break
            pause_left = max(0.0, pacer.pause_until - time.monotonic())
            is_paused = pause_left > 1.0
            if done != last_done or is_paused != last_paused:
                last_done = done
                last_paused = is_paused
                el = time.monotonic() - started_at
                spd = done / max(el, 0.1)
                with suppress(Exception):
                    await _edit_status(
                        ctx,
                        status,
                        _progress_panel(
                            done,
                            total,
                            sent,
                            failed,
                            dead,
                            speed=spd,
                            elapsed=el,
                            use_copy=use_copy,
                            scope=scope,
                            pace=pacer.rate,
                            floods=pacer.flood_events,
                            pause_left=pause_left,
                        ),
                    )

    reporter = asyncio.create_task(progress_reporter(), name="bcast_progress")
    try:
        max_w = CONCURRENCY if scope == "users" else GROUP_CONCURRENCY
        n_workers = min(max_w, max(1, total))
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
        # Also remove any previously flagged inactive rows from the active DB
        with suppress(Exception):
            purged = await dbase.purge_inactive_targets(scope)
            removed_db += purged.get("users", 0) + purged.get("groups", 0)
        ctx.application.bot_data["broadcast_running"] = False
        ctx.application.bot_data["broadcast_cancel"] = False
        ctx.application.bot_data.pop("broadcast_stop_event", None)
        ctx.application.bot_data.pop("broadcast_task", None)

    elapsed = time.monotonic() - started_at
    await _edit_status(
        ctx,
        status,
        _final_panel(
            owner,
            done,
            total,
            sent,
            failed,
            dead,
            reason,
            elapsed=elapsed,
            use_copy=use_copy,
            scope=scope,
            removed_total=max(dead, removed_db),
        ),
    )


async def _load_targets(scope: str) -> list[tuple[str, int]]:
    targets: list[tuple[str, int]] = []
    if scope in ("all", "groups", "chats", "-g"):
        chats = await dbase.get_broadcast_chats()
        targets.extend(("chats", c) for c in chats)
    if scope in ("all", "users", "-u"):
        users = await dbase.get_broadcast_users()
        targets.extend(("users", u) for u in users)
    return targets


def _trigger_stop(app) -> bool:
    """Signal the active broadcast to stop immediately. Returns True if a broadcast was running."""
    if not app.bot_data.get("broadcast_running"):
        return False
    app.bot_data["broadcast_cancel"] = True
    ev = app.bot_data.get("broadcast_stop_event")
    if isinstance(ev, asyncio.Event):
        ev.set()
    return True


async def _start_exclusive_broadcast(
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    owner,
    from_chat: int,
    src_msg_id: int,
    markup,
    scope: str,
    use_copy: bool,
    status_sender,
) -> tuple[bool, str]:
    """Atomically reserve the single broadcast slot, load targets, and launch `_run`.

    Returns `(started, error_message)`.
    """
    async with _BCAST_START_LOCK:
        if ctx.application.bot_data.get("broadcast_running"):
            return False, "A broadcast is already running — wait for it to finish or send /stopbcast."
        ctx.application.bot_data["broadcast_running"] = True
        ctx.application.bot_data["broadcast_cancel"] = False
        _PENDING.clear()

    try:
        targets = await _load_targets(scope)
        if not targets:
            ctx.application.bot_data["broadcast_running"] = False
            return False, "No active targets found for the selected scope."
        status = await status_sender(len(targets))
        task = ctx.application.create_task(
            _run(
                ctx,
                status,
                owner,
                from_chat,
                src_msg_id,
                targets,
                markup,
                use_copy=use_copy,
                scope=scope,
            )
        )
        ctx.application.bot_data["broadcast_task"] = task
        return True, ""
    except Exception:
        ctx.application.bot_data["broadcast_running"] = False
        ctx.application.bot_data["broadcast_cancel"] = False
        raise


async def stopbcast_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Owner-only /stopbcast (.stopbcast) fallback command to stop an ongoing broadcast immediately."""
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or user.id not in BROADCAST_OWNER_IDS:
        return
    if _trigger_stop(ctx.application):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Stopping Broadcast",
                "🛑 Stop signal sent to the ongoing broadcast.\n"
                "Workers will halt immediately and flush removed inactive DB targets.",
                fallback_emoji="🔥",
            ),
            reply_to=msg.message_id,
        )
    else:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("No Active Broadcast", "There is no broadcast currently running.", fallback_emoji="ℹ️"),
            reply_to=msg.message_id,
        )


async def broadcast_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    # 1) owner check — silently ignore everyone else
    if not msg or not chat or not user or user.id not in BROADCAST_OWNER_IDS:
        return
    # 2) must reply to the message that should be broadcast
    src = msg.reply_to_message
    if not src:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Broadcast Usage",
                "Reply to any message with <code>/broadcast</code> to choose:\n"
                "• <b>Groups Only</b>\n"
                "• <b>Users Only</b>\n"
                "• <b>Both (Groups + Users)</b>\n\n"
                "• Stop anytime with <code>/stopbcast</code>\n"
                "• Tip: add <code>copy</code> (<code>/broadcast copy</code>) to send without the forwarding tag.",
                fallback_emoji="📡",
            ),
            reply_to=msg.message_id,
        )
        return
    # 3) strictly one broadcast at a time
    if ctx.application.bot_data.get("broadcast_running"):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Broadcast Already Running",
                "Only one broadcast can run at a time.\nUse <code>/stopbcast</code> to stop the ongoing broadcast.",
                fallback_emoji="⚠️",
            ),
            reply_to=msg.message_id,
        )
        return

    args_low = [a.lower() for a in (ctx.args or [])]
    use_copy = "copy" in args_low or "-c" in args_low
    scope_args = [a for a in args_low if a not in ("copy", "-c", "forward", "fwd", "-f")]

    # If an explicit scope arg is supplied, launch exclusively; otherwise open the Rich Panel selector!
    if scope_args and scope_args[0] in ("all", "both", "groups", "chats", "-g", "users", "-u"):
        raw_scope = scope_args[0]
        scope = "all" if raw_scope == "both" else ("groups" if raw_scope in ("groups", "chats", "-g") else ("users" if raw_scope in ("users", "-u") else "all"))

        async def _send_initial(total_cnt: int):
            return await rp.send_panel(
                ctx,
                chat.id,
                _progress_panel(0, total_cnt, 0, 0, 0, use_copy=use_copy, scope=scope),
                reply_to=msg.message_id,
            )

        ok, err = await _start_exclusive_broadcast(
            ctx,
            owner=user,
            from_chat=chat.id,
            src_msg_id=src.message_id,
            markup=src.reply_markup,
            scope=scope,
            use_copy=use_copy,
            status_sender=_send_initial,
        )
        if not ok:
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel("Broadcast Skipped", esc(err), fallback_emoji="⚠️"),
                reply_to=msg.message_id,
            )
        return

    # Open interactive Rich Panel selector (Groups Only / Users Only / Both)
    try:
        st = await dbase.db_stats(force=True)
        g_cnt = st["active_groups"]
        u_cnt = st["active_users"]
    except Exception:
        g_cnt = u_cnt = 0

    tok = _new_pending(
        {
            "from_chat": chat.id,
            "src_msg_id": src.message_id,
            "markup": src.reply_markup,
            "owner_id": user.id,
            "use_copy": use_copy,
        }
    )
    await rp.send_panel(
        ctx,
        chat.id,
        _select_scope_panel(tok, g_cnt, u_cnt, use_copy=use_copy),
        reply_to=msg.message_id,
    )


async def broadcast_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    if qy.from_user.id not in BROADCAST_OWNER_IDS:
        await qy.answer("Owner only.", show_alert=True)
        return

    data = qy.data
    if data == "bcast:cancel":
        if _trigger_stop(ctx.application):
            await qy.answer("Stopping broadcast...")
        else:
            await qy.answer("No active broadcast.")
        return

    parts = data.split(":")
    if len(parts) == 3 and parts[1] == "abort":
        _PENDING.pop(parts[2], None)
        await qy.answer("Cancelled.")
        await rp.edit_panel(
            qy,
            rp.quick_panel("Broadcast Cancelled", "No messages were sent.", fallback_emoji="❌"),
        )
        return

    if len(parts) == 4 and parts[1] == "go":
        tok, scope = parts[2], parts[3]
        info = _PENDING.get(tok)
        if not info:
            await qy.answer("This broadcast menu has expired. Run /broadcast again.", show_alert=True)
            return
        if ctx.application.bot_data.get("broadcast_running"):
            await qy.answer("Only one broadcast can run at once! Use /stopbcast to stop it.", show_alert=True)
            return

        use_copy = bool(info.get("use_copy", USE_COPY))

        async def _edit_initial(total_cnt: int):
            await rp.edit_panel(
                qy,
                _progress_panel(0, total_cnt, 0, 0, 0, use_copy=use_copy, scope=scope),
            )
            return qy.message

        await qy.answer(f"Starting broadcast ({_scope_label(scope)})...")
        ok, err = await _start_exclusive_broadcast(
            ctx,
            owner=qy.from_user,
            from_chat=info["from_chat"],
            src_msg_id=info["src_msg_id"],
            markup=info.get("markup"),
            scope=scope,
            use_copy=use_copy,
            status_sender=_edit_initial,
        )
        if not ok:
            await rp.edit_panel(
                qy,
                rp.quick_panel("Broadcast Skipped", esc(err), fallback_emoji="⚠️"),
            )
        return

    await qy.answer()


def register(app):
    dual_command(app, "broadcast", broadcast_cmd, group_only=False)
    dual_command(app, ["stopbcast", "cancelbroadcast"], stopbcast_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(broadcast_cb, pattern=r"^bcast:"))
