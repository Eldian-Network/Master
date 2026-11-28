"""Max-Tier Error Handling, Adaptive Flood-Wait Management & High-Throughput Rate Limiting.

Designed for peak loads of 3,000+ API requests/min and 100,000+ incoming watcher messages/min:
  * Subclasses PTB's BaseRateLimiter (zero external dependencies) with:
      - Global token bucket (28 req/s steady, burst 35)
      - Per-chat token bucket (18 msg/min per group, 1 req/s per DM)
      - Priority bypass for moderation actions (delete/ban/restrict) over cosmetic edits
      - Adaptive RetryAfter (429) per-chat & global cooldown circuit breaker
      - Automatic retries with jittered backoff for TimedOut / NetworkError / RetryAfter
      - Bounded pending-queue load shedding so memory stays flat during floods
  * Per-user command cooldown throttle (CommandThrottle)
  * Global PTB error handler that categorizes, logs, migrates chats, and never crashes the loop
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import defaultdict
from typing import Any, Callable, Coroutine

from telegram.error import (
    BadRequest,
    ChatMigrated,
    Conflict,
    Forbidden,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.ext import BaseRateLimiter, ContextTypes

import database as dbase
from cache import TTLCache

log = logging.getLogger("resilience")

# Endpoints prioritized during extreme load spikes (never shed)
_HIGH_PRIORITY_ENDPOINTS = frozenset({
    "deleteMessage",
    "deleteMessages",
    "banChatMember",
    "restrictChatMember",
    "unbanChatMember",
    "promoteChatMember",
    "getChatMember",
    "getChatAdministrators",
})

# Cosmetic / low-priority endpoints safe to shed if queue is saturated or chat is in deep 429 cooldown
_SHEDDABLE_ENDPOINTS = frozenset({
    "sendChatAction",
    "editMessageText",
    "answerCallbackQuery",
    "setMessageReaction",
})


def _retry_seconds(err: RetryAfter) -> float:
    ra = err.retry_after
    return float(ra.total_seconds()) if hasattr(ra, "total_seconds") else float(ra)


class _TokenBucket:
    __slots__ = ("rate", "capacity", "tokens", "updated")

    def __init__(self, rate: float, capacity: float):
        self.rate = float(rate)
        self.capacity = float(capacity)
        self.tokens = float(capacity)
        self.updated = time.monotonic()

    def consume_wait(self) -> float:
        """Reserve 1 token; return seconds caller must sleep before proceeding."""
        now = time.monotonic()
        elapsed = max(0.0, now - self.updated)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        self.updated = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return 0.0
        deficit = 1.0 - self.tokens
        self.tokens = 0.0
        return deficit / self.rate


class MaxTierRateLimiter(BaseRateLimiter):
    """Dependency-free adaptive rate limiter + 429 flood-wait circuit breaker for PTB."""

    def __init__(
        self,
        *,
        overall_rate: float = 28.0,
        overall_burst: float = 35.0,
        group_rate_per_min: float = 19.0,
        dm_rate_per_sec: float = 1.0,
        max_retries: int = 4,
        max_inflight_queue: int = 600,
    ):
        self._global_bucket = _TokenBucket(overall_rate, overall_burst)
        self._group_rate = group_rate_per_min / 60.0
        self._dm_rate = dm_rate_per_sec
        self._chat_buckets: TTLCache = TTLCache(maxsize=15000, ttl=180.0)
        self._chat_cooldowns: TTLCache = TTLCache(maxsize=15000, ttl=600.0)
        self._global_cooldown_until: float = 0.0
        self._max_retries = max_retries
        self._max_queue = max_inflight_queue
        self._inflight = 0
        self._normal_inflight = 0
        self._lock = asyncio.Lock()

        self.stats: dict[str, int] = defaultdict(int)

    async def initialize(self) -> None:
        log.info(
            "MaxTierRateLimiter initialized (global=%.1f/s, group=%.1f/min, max_queue=%d)",
            self._global_bucket.rate,
            self._group_rate * 60.0,
            self._max_queue,
        )

    async def shutdown(self) -> None:
        self._chat_buckets.clear()
        self._chat_cooldowns.clear()

    def _chat_bucket_for(self, chat_id: int) -> _TokenBucket:
        b = self._chat_buckets.get(chat_id)
        if b is None:
            if chat_id < 0:
                b = _TokenBucket(self._group_rate, 6.0)
            else:
                b = _TokenBucket(self._dm_rate, 3.0)
            self._chat_buckets.set(chat_id, b)
        return b

    @staticmethod
    def _extract_chat_id(data: dict[str, Any] | None) -> int | None:
        if not data:
            return None
        cid = data.get("chat_id")
        if isinstance(cid, int):
            return cid
        if isinstance(cid, str) and cid.lstrip("-").isdigit():
            return int(cid)
        return None

    async def _wait_slot(self, endpoint: str, chat_id: int | None, is_high: bool) -> None:
        # Global flood-wait pause
        now = time.monotonic()
        if self._global_cooldown_until > now:
            await asyncio.sleep(min(self._global_cooldown_until - now, 30.0))

        # Per-chat flood-wait cooldown
        if chat_id is not None:
            cd_until = self._chat_cooldowns.get(chat_id)
            now = time.monotonic()
            if cd_until and cd_until > now:
                wait = cd_until - now
                if not is_high and wait > 20.0 and endpoint in _SHEDDABLE_ENDPOINTS:
                    self.stats["shed_cooldown"] += 1
                    raise RetryAfter(int(wait))
                await asyncio.sleep(min(wait, 30.0))

        async with self._lock:
            wait_global = self._global_bucket.consume_wait()
            wait_chat = 0.0
            if chat_id is not None and not is_high and endpoint.startswith(("send", "copy", "forward", "edit")):
                wait_chat = self._chat_bucket_for(chat_id).consume_wait()
            wait = max(wait_global, wait_chat)

        if wait > 0:
            self.stats["throttled"] += 1
            await asyncio.sleep(wait)

    async def process_request(
        self,
        callback: Callable[..., Coroutine[Any, Any, Any]],
        args: Any,
        kwargs: dict[str, Any],
        endpoint: str,
        data: dict[str, Any],
        rate_limit_args: Any,
    ) -> Any:
        # Never rate-limit long-polling getUpdates
        if endpoint == "getUpdates":
            return await callback(*args, **kwargs)

        is_high = endpoint in _HIGH_PRIORITY_ENDPOINTS
        is_low = isinstance(rate_limit_args, dict) and bool(rate_limit_args.get("low_priority"))
        chat_id = self._extract_chat_id(data)

        # Load shedding if queue saturates under extreme spam spikes
        if self._inflight >= self._max_queue and endpoint in _SHEDDABLE_ENDPOINTS:
            self.stats["shed_overload"] += 1
            raise TimedOut(f"Load-shed low-priority endpoint {endpoint} (inflight={self._inflight})")

        # Yield low-priority background traffic (e.g. broadcast) while interactive commands are inflight
        if is_low and self._normal_inflight > 0:
            await asyncio.sleep(0.06)

        self._inflight += 1
        if not is_low:
            self._normal_inflight += 1
        self.stats["requests"] += 1
        try:
            for attempt in range(self._max_retries + 1):
                if is_low and self._normal_inflight > 0:
                    await asyncio.sleep(0.05)
                await self._wait_slot(endpoint, chat_id, is_high)
                try:
                    return await callback(*args, **kwargs)
                except RetryAfter as e:
                    self.stats["flood_waits"] += 1
                    secs = _retry_seconds(e)
                    now = time.monotonic()
                    if chat_id is not None:
                        self._chat_cooldowns.set(chat_id, now + secs + 0.5, ttl=max(60.0, secs + 30.0))
                    # Let low-priority broadcast manage its own shared adaptive cooldown without 4x retry storms
                    if is_low:
                        log.warning("[floodwait] %s chat=%s wait=%.1fs (broadcast backoff)", endpoint, chat_id, secs)
                        raise
                    if secs >= 15.0:
                        self._global_cooldown_until = max(self._global_cooldown_until, now + min(secs, 20.0))
                    if attempt >= self._max_retries or secs > 45.0:
                        raise
                    self.stats["retries"] += 1
                    jitter = random.uniform(0.3, 1.0)
                    log.warning(
                        "[floodwait] %s chat=%s wait=%.1fs (attempt %d/%d)",
                        endpoint, chat_id, secs, attempt + 1, self._max_retries,
                    )
                    await asyncio.sleep(secs + jitter)
                except (BadRequest, Forbidden, ChatMigrated, Conflict):
                    # Non-transient Telegram API errors (note: BadRequest subclasses NetworkError in PTB)
                    raise
                except (TimedOut, NetworkError) as e:
                    self.stats["network_errors"] += 1
                    if attempt >= self._max_retries:
                        raise
                    self.stats["retries"] += 1
                    backoff = min(8.0, (0.6 * (2 ** attempt)) + random.uniform(0.1, 0.4))
                    log.debug("[net-retry] %s attempt=%d err=%s", endpoint, attempt + 1, e)
                    await asyncio.sleep(backoff)
        finally:
            self._inflight -= 1
            if not is_low:
                self._normal_inflight -= 1


class CommandThrottle:
    """Per-user command rate limiter to prevent command-flood DoS."""

    def __init__(self, cooldown_secs: float = 1.2, max_burst: int = 4, window_secs: float = 6.0):
        self._last = TTLCache(maxsize=50000, ttl=30.0)
        self._burst = TTLCache(maxsize=50000, ttl=window_secs)
        self.cooldown = cooldown_secs
        self.max_burst = max_burst
        self.window = window_secs
        self.blocked_count = 0

    def allow(self, user_id: int) -> bool:
        now = time.monotonic()
        hits = self._burst.get(user_id)
        if hits is None:
            hits = []
        hits = [t for t in hits if now - t <= self.window]
        if len(hits) >= self.max_burst:
            self.blocked_count += 1
            return False
        hits.append(now)
        self._burst.set(user_id, hits, ttl=self.window + 1.0)
        self._last.set(user_id, now)
        return True


# Singleton instances shared across bot & stats
RATE_LIMITER = MaxTierRateLimiter()
CMD_THROTTLE = CommandThrottle()
_error_counts: dict[str, int] = defaultdict(int)
_error_log_throttle = TTLCache(maxsize=2000, ttl=60.0)


def get_resilience_stats() -> dict[str, Any]:
    return {
        "requests": RATE_LIMITER.stats["requests"],
        "throttled": RATE_LIMITER.stats["throttled"],
        "flood_waits": RATE_LIMITER.stats["flood_waits"],
        "retries": RATE_LIMITER.stats["retries"],
        "network_errors": RATE_LIMITER.stats["network_errors"],
        "shed": RATE_LIMITER.stats["shed_overload"] + RATE_LIMITER.stats["shed_cooldown"],
        "inflight": RATE_LIMITER._inflight,
        "active_cooldowns": len(RATE_LIMITER._chat_cooldowns),
        "cmd_throttled": CMD_THROTTLE.blocked_count,
        "errors_total": sum(_error_counts.values()),
        "errors_by_type": dict(_error_counts),
    }


async def global_error_handler(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Global PTB error handler: categorizes errors, handles ChatMigrated, prevents log storms."""
    err = ctx.error
    if err is None:
        return
    name = type(err).__name__
    _error_counts[name] += 1

    if isinstance(err, ChatMigrated):
        try:
            chat = getattr(update, "effective_chat", None)
            if chat:
                await dbase.migrate_group_id(chat.id, err.new_chat_id)
                log.info("[error-handler] migrated chat %s -> %s", chat.id, err.new_chat_id)
        except Exception:
            pass
        return

    if isinstance(err, RetryAfter):
        key = ("429", int(_retry_seconds(err)))
        if key not in _error_log_throttle:
            _error_log_throttle.set(key, True, ttl=30.0)
            log.warning("[error-handler] RetryAfter %.1fs", _retry_seconds(err))
        return

    if isinstance(err, Forbidden):
        msg_l = str(err).lower()
        if any(k in msg_l for k in ("blocked", "kicked", "not a member", "deactivated")):
            chat = getattr(update, "effective_chat", None)
            if chat:
                col = "users" if chat.type == "private" else "chats"
                try:
                    await dbase.mark_broadcast_dead(col, chat.id)
                except Exception:
                    pass
        return

    if isinstance(err, BadRequest):
        low = str(err).lower()
        # Benign Telegram race conditions at high throughput
        if any(
            benign in low
            for benign in (
                "message is not modified",
                "message to delete not found",
                "message to edit not found",
                "query is too old",
                "message can't be deleted",
                "reply message not found",
            )
        ):
            return
        key = ("badreq", low[:80])
        if key not in _error_log_throttle:
            _error_log_throttle.set(key, True, ttl=60.0)
            log.warning("[error-handler] BadRequest: %s", err)
        return

    if isinstance(err, Conflict):
        log.error("[error-handler] Bot token Conflict (another instance is polling!): %s", err)
        return

    if isinstance(err, (TimedOut, NetworkError)):
        if "net" not in _error_log_throttle:
            _error_log_throttle.set("net", True, ttl=30.0)
            log.warning("[error-handler] Transient network issue (%s): %s", name, err)
        return

    # Unexpected exceptions: log traceback (throttled per exception type + message)
    key = ("exc", name, str(err)[:100])
    if key not in _error_log_throttle:
        _error_log_throttle.set(key, True, ttl=30.0)
        log.error("[error-handler] Unhandled %s: %s", name, err, exc_info=err)
