"""Helpers for inspecting Bot API 10.1+ Rich Messages (blocks, quotes, links, entities, RTL)."""
from __future__ import annotations

import unicodedata
from typing import Any

_RTL_BIDI = {"R", "AL", "RLE", "RLO", "RLI"}


def _raw_rich(msg) -> dict[str, Any] | None:
    if msg is None:
        return None
    rm = getattr(msg, "rich_message", None)
    if rm is None:
        ak = getattr(msg, "api_kwargs", None) or {}
        rm = ak.get("rich_message")
    if rm is None:
        return None
    if hasattr(rm, "to_dict"):
        return rm.to_dict()
    return rm if isinstance(rm, dict) else None


def has_rich(msg) -> bool:
    """Return True if the message carries a Bot API 10.1+ rich_message payload."""
    return _raw_rich(msg) is not None


def _walk_blocks(obj: Any, texts: list[str], urls: list[str], ent_types: set[str]) -> None:
    if isinstance(obj, dict):
        if isinstance(obj.get("text"), str):
            texts.append(obj["text"])
        if isinstance(obj.get("url"), str):
            urls.append(obj["url"])
        if isinstance(obj.get("entities"), list):
            for ent in obj["entities"]:
                if isinstance(ent, dict):
                    et = ent.get("type")
                    if et:
                        ent_types.add(str(et).lower())
                    if ent.get("url"):
                        urls.append(str(ent["url"]))
        for key in ("blocks", "buttons", "rows", "items", "cells"):
            if key in obj:
                _walk_blocks(obj[key], texts, urls, ent_types)
    elif isinstance(obj, list):
        for item in obj:
            _walk_blocks(item, texts, urls, ent_types)


def rich_text(msg) -> str:
    """Extract all plain text from a rich message's blocks."""
    rm = _raw_rich(msg)
    if not rm:
        return ""
    texts: list[str] = []
    _walk_blocks(rm, texts, [], set())
    return "\n".join(texts)


def rich_info(msg) -> tuple[list[str], set[str], bool]:
    """Return (urls, entity_types, has_rtl) from a rich message."""
    rm = _raw_rich(msg)
    if not rm:
        return [], set(), False
    texts: list[str] = []
    urls: list[str] = []
    ent_types: set[str] = set()
    _walk_blocks(rm, texts, urls, ent_types)
    joined = "\n".join(texts)
    has_rtl = any(
        ord(ch) > 127 and unicodedata.bidirectional(ch) in _RTL_BIDI
        for ch in joined
    ) if joined and not joined.isascii() else False
    return urls, ent_types, has_rtl
