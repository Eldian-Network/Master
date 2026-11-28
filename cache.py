"""Tiny dependency-free TTL cache used across the bot to cut Telegram API + MongoDB round-trips."""
from __future__ import annotations

import time
from collections import OrderedDict

_MISSING = object()


class TTLCache:
    """Dict-like cache: every key expires `ttl` seconds after being set; oldest keys are evicted
    once `maxsize` is reached. Supports `in`, `[]`, `get`, `pop`, `keys`, `clear`, `len`."""

    def __init__(self, maxsize: int = 10000, ttl: float = 60.0):
        self.maxsize = maxsize
        self.ttl = ttl
        self._data: OrderedDict[object, tuple[float, object]] = OrderedDict()

    def _alive(self, key):
        item = self._data.get(key, _MISSING)
        if item is _MISSING:
            return _MISSING
        expires, value = item
        if expires < time.monotonic():
            self._data.pop(key, None)
            return _MISSING
        return value

    def set(self, key, value, ttl: float | None = None):
        self._data.pop(key, None)
        self._data[key] = (time.monotonic() + (self.ttl if ttl is None else ttl), value)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def get(self, key, default=None):
        v = self._alive(key)
        return default if v is _MISSING else v

    def get_with_hit(self, key):
        """Return (True, value) if key is present and not expired, else (False, None)."""
        v = self._alive(key)
        if v is _MISSING:
            return False, None
        return True, v

    def pop(self, key, default=None):
        item = self._data.pop(key, _MISSING)
        return default if item is _MISSING else item[1]

    def keys(self):
        now = time.monotonic()
        return [k for k, (exp, _) in list(self._data.items()) if exp >= now]

    def clear(self):
        self._data.clear()

    def __contains__(self, key):
        return self._alive(key) is not _MISSING

    def __getitem__(self, key):
        v = self._alive(key)
        if v is _MISSING:
            raise KeyError(key)
        return v

    def __setitem__(self, key, value):
        self.set(key, value)

    def __delitem__(self, key):
        self._data.pop(key, None)

    def __len__(self):
        return len(self._data)
