"""Async MongoDB database layer (local-hosted MongoDB) with hot-path TTLCache for 100k msg/min load."""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from pymongo import AsyncMongoClient, UpdateOne
from pymongo.errors import OperationFailure, PyMongoError

import config
from cache import TTLCache

log = logging.getLogger("database")

_client: AsyncMongoClient | None = None
_db = None

# Exposed collection handles (initialized in init_db)
users = None
groups = None
chats = None  # alias for groups/chat_settings compatibility
user_chats = None
guardian = None
scheduled_deletions = None
chat_settings = None
warns = None
gmute = None
gban = None
antiflood = None
cleancommand = None
filters_col = None
nightmode = None
logchannel = None
locks_col = None
approved_col = None
system_meta = None
announcements_col = None
couples_col = None
waifus_col = None
user_info_col = None
wordseek_scores = None
wordseek_history = None
join_request_settings = None
join_verified_users = None

# Hot-path read caches (invalidated immediately on writes) -> dramatically cuts DB load at 100k msg/min
_CFG_CACHE = TTLCache(maxsize=10000, ttl=30.0)
_CLEAN_CACHE = TTLCache(maxsize=10000, ttl=45.0)
_LOGCH_CACHE = TTLCache(maxsize=10000, ttl=45.0)
_FILTER_CACHE = TTLCache(maxsize=25000, ttl=45.0)
_LOCKS_DB_CACHE = TTLCache(maxsize=10000, ttl=30.0)
_AF_CACHE = TTLCache(maxsize=10000, ttl=45.0)
_ANN_CACHE = TTLCache(maxsize=10000, ttl=60.0)


def _ensure_db():
    if _db is None:
        raise RuntimeError("Database not initialized. Call await database.init_db() first.")
    return _db


async def init_db(uri: str | None = None, db_name: str | None = None) -> None:
    """Connect to local MongoDB with high-concurrency pool settings and ensure indexes."""
    global _client, _db
    global users, groups, chats, user_chats, guardian, scheduled_deletions
    global chat_settings, warns, gmute, gban
    global antiflood, cleancommand, filters_col, nightmode, logchannel
    global locks_col, approved_col, system_meta
    global announcements_col, couples_col, waifus_col, user_info_col
    global wordseek_scores, wordseek_history, join_request_settings, join_verified_users

    target_uri = uri or config.MONGO_URI
    target_db = db_name or config.MONGO_DB

    _client = AsyncMongoClient(
        target_uri,
        maxPoolSize=config.MONGO_MAX_POOL,
        minPoolSize=10,
        maxIdleTimeMS=30000,
        serverSelectionTimeoutMS=5000,
    )
    _db = _client[target_db]

    users = _db["users"]
    groups = _db["groups"]
    chats = _db["chat_settings"]
    user_chats = _db["user_chats"]
    guardian = _db["guardian"]
    scheduled_deletions = _db["scheduled_deletions"]
    chat_settings = _db["chat_settings"]
    warns = _db["warns"]
    gmute = _db["gmute"]
    gban = _db["gban"]
    antiflood = _db["antiflood"]
    cleancommand = _db["cleancommand"]
    filters_col = _db["filters"]
    nightmode = _db["nightmode"]
    logchannel = _db["logchannel"]
    locks_col = _db["locks"]
    approved_col = _db["approved"]
    system_meta = _db["system_meta"]
    announcements_col = _db["announcements"]
    couples_col = _db["couples"]
    waifus_col = _db["waifus"]
    user_info_col = _db["user_info"]
    wordseek_scores = _db["wordseek_scores"]
    wordseek_history = _db["wordseek_history"]
    join_request_settings = _db["join_request_settings"]
    join_verified_users = _db["join_verified_users"]

    await _client.admin.command("ping")

    async def _ensure_index(col, keys, **kwargs):
        try:
            await col.create_index(keys, **kwargs)
        except OperationFailure as e:
            if e.code in (85, 86):
                # Index already exists on the same key with slightly different legacy options (e.g., non-sparse)
                log.debug("Index already exists on %s (%s)", col.name, keys)
            else:
                log.warning("Index notice on %s (%s): %s", col.name, keys, e)

    # Indexes (sparse=True on unique ID fields keeps existing legacy collections safe)
    await _ensure_index(users, "user_id", unique=True, sparse=True)
    await _ensure_index(users, "username_lower")
    await _ensure_index(users, "active")
    await _ensure_index(groups, "chat_id", unique=True, sparse=True)
    await _ensure_index(groups, "active")
    await _ensure_index(user_chats, [("user_id", 1), ("chat_id", 1)], unique=True)
    await _ensure_index(user_chats, "chat_id")
    await _ensure_index(guardian, "chat_id", unique=True, sparse=True)
    await _ensure_index(scheduled_deletions, [("chat_id", 1), ("message_id", 1)], unique=True)
    await _ensure_index(scheduled_deletions, "delete_at")
    await _ensure_index(chat_settings, "chat_id", unique=True, sparse=True)
    await _ensure_index(warns, [("chat_id", 1), ("user_id", 1)], unique=True)
    await _ensure_index(gmute, "user_id", unique=True, sparse=True)
    await _ensure_index(gban, "user_id", unique=True, sparse=True)
    await _ensure_index(antiflood, "chat_id", unique=True, sparse=True)
    await _ensure_index(cleancommand, "chat_id", unique=True, sparse=True)
    await _ensure_index(filters_col, [("chat_id", 1), ("keyword", 1)], unique=True)
    await _ensure_index(nightmode, "chat_id", unique=True, sparse=True)
    await _ensure_index(logchannel, "chat_id", unique=True, sparse=True)
    await _ensure_index(logchannel, "channel_id")
    await _ensure_index(locks_col, "chat_id", unique=True, sparse=True)
    await _ensure_index(approved_col, [("chat_id", 1), ("user_id", 1)], unique=True)
    await _ensure_index(announcements_col, "chat_id", unique=True, sparse=True)
    await _ensure_index(couples_col, "chat_id", unique=True, sparse=True)
    await _ensure_index(waifus_col, [("chat_id", 1), ("user_id", 1)], unique=True)
    await _ensure_index(user_info_col, "user_id", unique=True, sparse=True)
    await _ensure_index(wordseek_scores, [("chat_id", 1), ("length", 1), ("ts", -1)])
    await _ensure_index(wordseek_scores, [("length", 1), ("ts", -1)])
    await _ensure_index(wordseek_scores, [("chat_id", 1), ("user_id", 1)])
    await _ensure_index(wordseek_history, "chat_id", unique=True, sparse=True)
    await _ensure_index(join_request_settings, "chat_id", unique=True, sparse=True)
    await _ensure_index(join_verified_users, "user_id", unique=True, sparse=True)

    log.info("Connected to local MongoDB: %s / %s (pool=%d)", target_uri, target_db, config.MONGO_MAX_POOL)


async def close_db() -> None:
    global _client, _db
    if _client is not None:
        await _client.close()
        _client = None
        _db = None


_STATS_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_STATS_CACHE_TTL = 15.0


def invalidate_stats_cache() -> None:
    _STATS_CACHE["ts"] = 0.0
    _STATS_CACHE["data"] = None


async def count_users() -> int:
    _ensure_db()
    return int(await users.estimated_document_count())


async def count_groups() -> int:
    _ensure_db()
    return int(await groups.estimated_document_count())


async def db_stats(*, force: bool = False) -> dict[str, int]:
    _ensure_db()
    now = time.monotonic()
    if not force and _STATS_CACHE["data"] is not None and (now - _STATS_CACHE["ts"]) < _STATS_CACHE_TTL:
        return dict(_STATS_CACHE["data"])
    total_u = int(await users.estimated_document_count())
    total_g = int(await groups.estimated_document_count())
    dead_u = int(await users.count_documents({"active": False}))
    dead_g = int(await groups.count_documents({"active": False}))
    data = {
        "users": total_u,
        "active_users": max(0, total_u - dead_u),
        "groups": total_g,
        "active_groups": max(0, total_g - dead_g),
        "gmuted": int(await gmute.estimated_document_count()),
        "gbanned": int(await gban.estimated_document_count()),
    }
    _STATS_CACHE["ts"] = now
    _STATS_CACHE["data"] = data
    return dict(data)


async def detailed_stats() -> dict[str, Any]:
    _ensure_db()
    t0 = time.perf_counter()
    await _client.admin.command("ping")
    ping_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    total_users = await users.count_documents({})
    active_users = await users.count_documents({"active": {"$ne": False}})
    total_groups = await groups.count_documents({})
    active_groups = await groups.count_documents({"active": {"$ne": False}})

    guardian_on = await guardian.count_documents({"enabled": True})
    pending_dels = await scheduled_deletions.count_documents({})
    nsfw_on = await chat_settings.count_documents({"nsfw_on": True})
    wf_active = await chat_settings.count_documents({"wf_on": True})
    raid_on = await chat_settings.count_documents({"raid_mode": True})
    af_on = await antiflood.count_documents({"$or": [{"limit": {"$gt": 0}}, {"timer_count": {"$gt": 0}}]})
    nm_on = await nightmode.count_documents({"enabled": True})
    lc_on = await logchannel.count_documents({"channel_id": {"$exists": True, "$ne": None}})
    fl_cnt = await filters_col.count_documents({})
    total_warns = await warns.count_documents({"count": {"$gt": 0}})
    gmuted_cnt = await gmute.count_documents({})
    gbanned_cnt = await gban.count_documents({})

    return {
        "ping_ms": ping_ms,
        "total_users": total_users,
        "active_users": active_users,
        "dead_users": max(0, total_users - active_users),
        "total_groups": total_groups,
        "active_groups": active_groups,
        "dead_groups": max(0, total_groups - active_groups),
        "guardian_on": guardian_on,
        "pending_deletions": pending_dels,
        "nsfw_on": nsfw_on,
        "wf_active": wf_active,
        "raid_on": raid_on,
        "antiflood_on": af_on,
        "nightmode_on": nm_on,
        "logchannel_on": lc_on,
        "filters_count": fl_cnt,
        "warned_users": total_warns,
        "gmuted": gmuted_cnt,
        "gbanned": gbanned_cnt,
    }


# ───────────────────────── BROADCAST TARGETS ─────────────────────────
async def get_broadcast_chats() -> list[int]:
    _ensure_db()
    out: list[int] = []
    async for d in groups.find({"active": {"$ne": False}}, {"chat_id": 1}, batch_size=5000):
        cid = d.get("chat_id")
        if cid is not None:
            out.append(int(cid))
    return out


async def get_broadcast_users() -> list[int]:
    _ensure_db()
    out: list[int] = []
    async for d in users.find({"active": {"$ne": False}}, {"user_id": 1}, batch_size=5000):
        uid = d.get("user_id")
        if uid is not None:
            out.append(int(uid))
    return out


async def mark_broadcast_dead(col: str, target_id: int) -> None:
    _ensure_db()
    if col in ("chats", "groups"):
        await groups.update_one(
            {"chat_id": int(target_id)},
            {"$set": {"active": False, "dead_at": time.time()}},
        )
    elif col == "users":
        await users.update_one(
            {"user_id": int(target_id)},
            {"$set": {"active": False, "dead_at": time.time()}},
        )


async def mark_broadcast_dead_bulk(col: str, target_ids: list[int]) -> None:
    if not target_ids:
        return
    _ensure_db()
    now = time.time()
    ids = [int(x) for x in target_ids]
    if col in ("chats", "groups"):
        await groups.update_many(
            {"chat_id": {"$in": ids}},
            {"$set": {"active": False, "dead_at": now}},
        )
    elif col == "users":
        await users.update_many(
            {"user_id": {"$in": ids}},
            {"$set": {"active": False, "dead_at": now}},
        )
    invalidate_stats_cache()


async def remove_broadcast_dead_bulk(col: str, target_ids: list[int]) -> int:
    """Permanently delete inactive/dead users or groups from the active DB collections."""
    if not target_ids:
        return 0
    _ensure_db()
    ids = [int(x) for x in target_ids]
    deleted = 0
    if col in ("chats", "groups"):
        res = await groups.delete_many({"chat_id": {"$in": ids}})
        deleted = int(res.deleted_count)
    elif col == "users":
        res = await users.delete_many({"user_id": {"$in": ids}})
        deleted = int(res.deleted_count)
    if deleted:
        invalidate_stats_cache()
    return deleted


async def purge_inactive_targets(scope: str = "all") -> dict[str, int]:
    """Delete any documents flagged active=False from active users/groups collections."""
    _ensure_db()
    removed = {"users": 0, "groups": 0}
    if scope in ("all", "groups", "chats"):
        res_g = await groups.delete_many({"active": False})
        removed["groups"] = int(res_g.deleted_count)
    if scope in ("all", "users"):
        res_u = await users.delete_many({"active": False})
        removed["users"] = int(res_u.deleted_count)
    if removed["users"] or removed["groups"]:
        invalidate_stats_cache()
    return removed


async def migrate_group_id(old_chat_id: int, new_chat_id: int) -> None:
    _ensure_db()
    old_doc = await groups.find_one({"chat_id": int(old_chat_id)})
    await groups.update_one(
        {"chat_id": int(old_chat_id)},
        {"$set": {"active": False, "migrated_to": int(new_chat_id)}},
    )
    title = old_doc.get("chat_title") if old_doc else str(new_chat_id)
    uname = old_doc.get("username") if old_doc else None
    await upsert_group(int(new_chat_id), title, uname)


# ───────────────────────── USERS & GROUPS ─────────────────────────
async def add_user(user_id: int, first_name: str | None, username: str | None = None) -> None:
    _ensure_db()
    uname = (username or "").lstrip("@") or None
    await users.update_one(
        {"user_id": int(user_id)},
        {
            "$set": {
                "first_name": first_name or str(user_id),
                "username": uname,
                "username_lower": uname.lower() if uname else None,
                "active": True,
                "last_seen": time.time(),
            },
            "$setOnInsert": {"created_at": time.time()},
        },
        upsert=True,
    )


async def get_user(user_id: int) -> dict[str, Any] | None:
    _ensure_db()
    return await users.find_one({"user_id": int(user_id)})


async def find_user_by_username(username: str) -> dict[str, Any] | None:
    _ensure_db()
    clean = username.lstrip("@").lower()
    return await users.find_one({"username_lower": clean})


async def upsert_group(chat_id: int, title: str | None, username: str | None = None) -> None:
    _ensure_db()
    await groups.update_one(
        {"chat_id": int(chat_id)},
        {
            "$set": {
                "chat_title": title or str(chat_id),
                "username": username,
                "active": True,
                "last_active": time.time(),
            },
            "$setOnInsert": {"added_at": time.time()},
        },
        upsert=True,
    )


save_chat = upsert_group


async def get_all_groups() -> list[dict[str, Any]]:
    _ensure_db()
    return await groups.find({}).to_list(length=5000)


async def track_user_chat(user_id: int, chat_id: int) -> None:
    _ensure_db()
    await user_chats.update_one(
        {"user_id": int(user_id), "chat_id": int(chat_id)},
        {"$set": {"updated_at": time.time()}},
        upsert=True,
    )


async def get_common_chat_ids(user_id: int) -> list[int]:
    _ensure_db()
    docs = await user_chats.find({"user_id": int(user_id)}, {"chat_id": 1}).to_list(length=5000)
    chat_ids = {int(d["chat_id"]) for d in docs}
    all_g = await groups.find({"active": {"$ne": False}}, {"chat_id": 1}).to_list(length=5000)
    for g in all_g:
        chat_ids.add(int(g["chat_id"]))
    return list(chat_ids)


# ───────────────────────── GUARDIAN CONFIG ─────────────────────────
async def guardian_get(chat_id: int) -> dict[str, Any] | None:
    _ensure_db()
    return await guardian.find_one({"chat_id": int(chat_id)})


async def guardian_set(chat_id: int, **fields: Any) -> None:
    _ensure_db()
    await guardian.update_one(
        {"chat_id": int(chat_id)},
        {"$set": fields, "$setOnInsert": {"permitted_users": []}},
        upsert=True,
    )


async def guardian_permit_add(chat_id: int, user_id: int, name: str) -> None:
    _ensure_db()
    await guardian.update_one(
        {"chat_id": int(chat_id)},
        {"$pull": {"permitted_users": {"id": int(user_id)}}},
        upsert=True,
    )
    await guardian.update_one(
        {"chat_id": int(chat_id)},
        {"$push": {"permitted_users": {"id": int(user_id), "name": name}}},
        upsert=True,
    )


async def guardian_permit_remove(chat_id: int, user_id: int) -> bool:
    _ensure_db()
    res = await guardian.update_one(
        {"chat_id": int(chat_id)},
        {"$pull": {"permitted_users": {"id": int(user_id)}}},
    )
    return res.modified_count > 0


# ───────────────────────── SCHEDULED DELETIONS ─────────────────────────
async def schedule_deletion_add(
    chat_id: int, message_id: int, delete_at: float, note_text: str = ""
) -> None:
    _ensure_db()
    await scheduled_deletions.update_one(
        {"chat_id": int(chat_id), "message_id": int(message_id)},
        {"$set": {"delete_at": float(delete_at), "note_text": note_text}},
        upsert=True,
    )


async def schedule_deletion_remove(chat_id: int, message_id: int) -> None:
    _ensure_db()
    await scheduled_deletions.delete_one(
        {"chat_id": int(chat_id), "message_id": int(message_id)}
    )


async def schedule_deletion_list_pending() -> list[dict[str, Any]]:
    _ensure_db()
    return await scheduled_deletions.find({}).to_list(length=10000)


# ───────────────────────── PER-CHAT SETTINGS (NSFW / WORDFILTER / WELCOME / RULES) ─────────────────────────
async def cfg_get(chat_id: int) -> dict[str, Any]:
    _ensure_db()
    hit, val = _CFG_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    doc = await chat_settings.find_one({"chat_id": int(chat_id)}) or {}
    _CFG_CACHE.set(chat_id, doc)
    return doc


async def cfg_set(chat_id: int, **fields: Any) -> None:
    _ensure_db()
    await chat_settings.update_one(
        {"chat_id": int(chat_id)},
        {"$set": fields},
        upsert=True,
    )
    _CFG_CACHE.pop(chat_id, None)


async def save_welcome(chat_id: int, data: dict[str, Any]) -> None:
    await cfg_set(chat_id, welcome=data)


async def reset_welcome(chat_id: int) -> None:
    _ensure_db()
    await chat_settings.update_one(
        {"chat_id": int(chat_id)},
        {"$unset": {"welcome": ""}},
        upsert=True,
    )
    _CFG_CACHE.pop(chat_id, None)


async def reset_goodbye(chat_id: int) -> None:
    _ensure_db()
    await chat_settings.update_one(
        {"chat_id": int(chat_id)},
        {"$unset": {"goodbye": ""}},
        upsert=True,
    )
    _CFG_CACHE.pop(chat_id, None)


# ───────────────────────── ANTIFLOOD (ROSE-STYLE) ─────────────────────────
async def antiflood_get(chat_id: int) -> dict[str, Any] | None:
    _ensure_db()
    hit, val = _AF_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    doc = await antiflood.find_one({"chat_id": int(chat_id)})
    _AF_CACHE.set(chat_id, doc)
    return doc


async def antiflood_set(chat_id: int, **fields: Any) -> None:
    _ensure_db()
    await antiflood.update_one(
        {"chat_id": int(chat_id)},
        {"$set": fields},
        upsert=True,
    )
    _AF_CACHE.pop(chat_id, None)


# ───────────────────────── CLEAN COMMAND ─────────────────────────
async def clean_get(chat_id: int) -> dict[str, Any] | None:
    _ensure_db()
    hit, val = _CLEAN_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    doc = await cleancommand.find_one({"chat_id": int(chat_id)})
    _CLEAN_CACHE.set(chat_id, doc)
    return doc


async def clean_set(chat_id: int, **fields: Any) -> None:
    _ensure_db()
    await cleancommand.update_one(
        {"chat_id": int(chat_id)},
        {"$set": fields},
        upsert=True,
    )
    _CLEAN_CACHE.pop(chat_id, None)


# ───────────────────────── ROSE FILTERS ─────────────────────────
async def filter_set(chat_id: int, keyword: str, data: dict[str, Any]) -> None:
    _ensure_db()
    kw = keyword.strip().lower()
    doc = dict(data)
    doc["chat_id"] = int(chat_id)
    doc["keyword"] = kw
    await filters_col.update_one(
        {"chat_id": int(chat_id), "keyword": kw},
        {"$set": doc},
        upsert=True,
    )
    _FILTER_CACHE.set((int(chat_id), kw), doc)


async def filter_get(chat_id: int, keyword: str) -> dict[str, Any] | None:
    _ensure_db()
    key = (int(chat_id), keyword.strip().lower())
    hit, val = _FILTER_CACHE.get_with_hit(key)
    if hit:
        return val
    doc = await filters_col.find_one({"chat_id": key[0], "keyword": key[1]})
    _FILTER_CACHE.set(key, doc)
    return doc


async def filter_delete(chat_id: int, keyword: str) -> bool:
    _ensure_db()
    key = (int(chat_id), keyword.strip().lower())
    res = await filters_col.delete_one({"chat_id": key[0], "keyword": key[1]})
    _FILTER_CACHE.pop(key, None)
    return res.deleted_count > 0


async def filter_list(chat_id: int) -> list[dict[str, Any]]:
    _ensure_db()
    return await filters_col.find({"chat_id": int(chat_id)}).sort("keyword", 1).to_list(length=500)


async def filter_delete_all(chat_id: int) -> int:
    _ensure_db()
    res = await filters_col.delete_many({"chat_id": int(chat_id)})
    _FILTER_CACHE.clear()
    return int(res.deleted_count)


# ───────────────────────── NIGHTMODE ─────────────────────────
async def nightmode_enabled() -> list[dict[str, Any]]:
    _ensure_db()
    docs = await nightmode.find({"enabled": True}).to_list(length=10000)
    return [{"chat_id": int(d["chat_id"]), "state": d.get("state", "day")} for d in docs]


async def nightmode_set(chat_id: int, enabled: bool, by: int = 0, state: str = "day") -> None:
    _ensure_db()
    await nightmode.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"enabled": bool(enabled), "by": int(by), "state": state, "updated_at": time.time()}},
        upsert=True,
    )


async def nightmode_set_state(chat_id: int, state: str) -> None:
    _ensure_db()
    await nightmode.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"state": state, "updated_at": time.time()}},
    )


async def nightmode_migrate(old_chat_id: int, new_chat_id: int) -> None:
    _ensure_db()
    doc = await nightmode.find_one({"chat_id": int(old_chat_id)})
    await nightmode.delete_one({"chat_id": int(old_chat_id)})
    if doc:
        await nightmode_set(int(new_chat_id), bool(doc.get("enabled", True)), doc.get("by", 0), doc.get("state", "day"))


async def nightmode_delete(chat_id: int) -> None:
    _ensure_db()
    await nightmode.delete_one({"chat_id": int(chat_id)})


# ───────────────────────── LOG CHANNEL ─────────────────────────
async def logchannel_get(chat_id: int) -> dict[str, Any] | None:
    _ensure_db()
    hit, val = _LOGCH_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    doc = await logchannel.find_one({"chat_id": int(chat_id)})
    _LOGCH_CACHE.set(chat_id, doc)
    return doc


async def logchannel_set(
    chat_id: int, channel_id: int, channel_name: str, set_by: int, chat_title: str = ""
) -> None:
    _ensure_db()
    await logchannel.update_one(
        {"chat_id": int(chat_id)},
        {
            "$set": {
                "channel_id": int(channel_id),
                "channel_name": channel_name,
                "chat_title": chat_title,
                "set_by": int(set_by),
                "updated_at": time.time(),
            }
        },
        upsert=True,
    )
    _LOGCH_CACHE.pop(chat_id, None)


async def logchannel_unset(chat_id: int) -> bool:
    _ensure_db()
    res = await logchannel.delete_one({"chat_id": int(chat_id)})
    _LOGCH_CACHE.pop(chat_id, None)
    return res.deleted_count > 0


async def logchannel_unset_by_channel(channel_id: int) -> int:
    _ensure_db()
    docs = await logchannel.find({"channel_id": int(channel_id)}, {"chat_id": 1}).to_list(length=5000)
    res = await logchannel.delete_many({"channel_id": int(channel_id)})
    for d in docs:
        _LOGCH_CACHE.pop(int(d["chat_id"]), None)
    return int(res.deleted_count)


async def logchannel_groups_for_channel(channel_id: int) -> list[dict[str, Any]]:
    _ensure_db()
    return await logchannel.find({"channel_id": int(channel_id)}).to_list(length=500)


# ───────────────────────── LOCKS & APPROVED USERS ─────────────────────────
async def locks_get(chat_id: int) -> dict[str, Any]:
    _ensure_db()
    hit, val = _LOCKS_DB_CACHE.get_with_hit(chat_id)
    if hit:
        return val
    doc = await locks_col.find_one({"chat_id": int(chat_id)}) or {}
    app_docs = await approved_col.find({"chat_id": int(chat_id)}).to_list(length=2000)
    approved = {int(d["user_id"]): d.get("name", "User") for d in app_docs}
    data = {
        "locks": set(doc.get("locks") or []),
        "unlocks": set(doc.get("unlocks") or []),
        "approved": approved,
    }
    _LOCKS_DB_CACHE.set(chat_id, data)
    return data


async def locks_set_locks(chat_id: int, locks: set[str]) -> None:
    _ensure_db()
    await locks_col.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"locks": sorted(locks)}},
        upsert=True,
    )
    _LOCKS_DB_CACHE.pop(chat_id, None)


async def locks_set_unlocks(chat_id: int, unlocks: set[str]) -> None:
    _ensure_db()
    await locks_col.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"unlocks": sorted(unlocks)}},
        upsert=True,
    )
    _LOCKS_DB_CACHE.pop(chat_id, None)


async def approved_add(chat_id: int, user_id: int, name: str) -> None:
    _ensure_db()
    await approved_col.update_one(
        {"chat_id": int(chat_id), "user_id": int(user_id)},
        {"$set": {"name": name, "added_at": time.time()}},
        upsert=True,
    )
    _LOCKS_DB_CACHE.pop(chat_id, None)


async def approved_remove(chat_id: int, user_id: int) -> bool:
    _ensure_db()
    res = await approved_col.delete_one({"chat_id": int(chat_id), "user_id": int(user_id)})
    _LOCKS_DB_CACHE.pop(chat_id, None)
    return res.deleted_count > 0


async def approved_list(chat_id: int) -> dict[int, str]:
    _ensure_db()
    docs = await approved_col.find({"chat_id": int(chat_id)}).to_list(length=2000)
    return {int(d["user_id"]): d.get("name", "User") for d in docs}


# ───────────────────────── BACKUP METADATA ─────────────────────────
async def set_latest_backup_meta(
    file_id: str, message_id: int | None = None, chat_id: int | None = None
) -> None:
    _ensure_db()
    await system_meta.update_one(
        {"_id": "latest_backup"},
        {
            "$set": {
                "file_id": file_id,
                "message_id": message_id,
                "chat_id": chat_id,
                "updated": time.time(),
            }
        },
        upsert=True,
    )


async def get_latest_backup_meta() -> dict[str, Any] | None:
    _ensure_db()
    return await system_meta.find_one({"_id": "latest_backup"})


# ───────────────────────── WARNINGS ─────────────────────────
async def warn_add(chat_id: int, user_id: int, reason: str = "") -> int:
    _ensure_db()
    doc = await warns.find_one_and_update(
        {"chat_id": int(chat_id), "user_id": int(user_id)},
        {
            "$inc": {"count": 1},
            "$push": {"reasons": {"reason": reason, "ts": time.time()}},
        },
        upsert=True,
        return_document=True,
    )
    return int(doc.get("count", 1))


async def warn_remove(chat_id: int, user_id: int) -> int:
    _ensure_db()
    doc = await warns.find_one({"chat_id": int(chat_id), "user_id": int(user_id)})
    if not doc or int(doc.get("count", 0)) <= 0:
        return 0
    new_count = max(0, int(doc["count"]) - 1)
    await warns.update_one(
        {"chat_id": int(chat_id), "user_id": int(user_id)},
        {"$set": {"count": new_count}, "$pop": {"reasons": 1}},
    )
    return new_count


async def warn_get(chat_id: int, user_id: int) -> dict[str, Any]:
    _ensure_db()
    return await warns.find_one({"chat_id": int(chat_id), "user_id": int(user_id)}) or {
        "count": 0,
        "reasons": [],
    }


async def warn_reset(chat_id: int, user_id: int) -> None:
    _ensure_db()
    await warns.delete_one({"chat_id": int(chat_id), "user_id": int(user_id)})


# ───────────────────────── GLOBAL MUTE (GMUTE) ─────────────────────────
async def add_to_gmute(user_id: int, first_name: str | None, username: str | None) -> None:
    _ensure_db()
    await gmute.update_one(
        {"user_id": int(user_id)},
        {"$set": {"first_name": first_name or str(user_id), "username": username, "muted_at": time.time()}},
        upsert=True,
    )


async def remove_from_gmute(user_id: int) -> bool:
    _ensure_db()
    res = await gmute.delete_one({"user_id": int(user_id)})
    return res.deleted_count > 0


async def is_user_gmuted(user_id: int) -> bool:
    _ensure_db()
    return (await gmute.find_one({"user_id": int(user_id)}, {"_id": 1})) is not None


async def get_all_gmuted_users() -> list[dict[str, Any]]:
    _ensure_db()
    return await gmute.find({}).to_list(length=5000)


async def remove_all_gmuted_users() -> int:
    _ensure_db()
    res = await gmute.delete_many({})
    return int(res.deleted_count)


# ───────────────────────── GLOBAL BAN (GBAN) ─────────────────────────
async def add_to_gban(user_id: int, first_name: str | None, username: str | None) -> None:
    _ensure_db()
    await gban.update_one(
        {"user_id": int(user_id)},
        {
            "$set": {"first_name": first_name or str(user_id), "username": username, "banned_at": time.time()},
            "$setOnInsert": {"banned_chats": []},
        },
        upsert=True,
    )


async def remove_from_gban(user_id: int) -> bool:
    _ensure_db()
    res = await gban.delete_one({"user_id": int(user_id)})
    return res.deleted_count > 0


async def is_user_gbanned(user_id: int) -> bool:
    _ensure_db()
    return (await gban.find_one({"user_id": int(user_id)}, {"_id": 1})) is not None


async def get_all_gbanned_users() -> list[dict[str, Any]]:
    _ensure_db()
    return await gban.find({}).to_list(length=5000)


async def remove_all_gbanned_users() -> int:
    _ensure_db()
    res = await gban.delete_many({})
    return int(res.deleted_count)


async def save_banned_chats(user_id: int, chat_id: int) -> None:
    _ensure_db()
    await gban.update_one(
        {"user_id": int(user_id)},
        {"$addToSet": {"banned_chats": int(chat_id)}},
    )


async def get_banned_chats(user_id: int) -> list[int]:
    _ensure_db()
    doc = await gban.find_one({"user_id": int(user_id)}, {"banned_chats": 1})
    if not doc:
        return []
    return [int(c) for c in doc.get("banned_chats", [])]


# ───────────────────────── GROUP MEMBERS & COMMON CHATS ─────────────────────────
async def get_common_chat_count(user_id: int) -> int:
    _ensure_db()
    return int(await user_chats.count_documents({"user_id": int(user_id)}))


async def get_group_members_from_db(chat_id: int, limit: int = 200) -> list[dict[str, Any]]:
    """Return tracked users who have spoken in this group (for /couple, /waifu, /tagall)."""
    _ensure_db()
    pairs = await user_chats.find({"chat_id": int(chat_id)}, {"user_id": 1}).to_list(length=limit)
    uids = [int(p["user_id"]) for p in pairs]
    if not uids:
        return []
    docs = await users.find({"user_id": {"$in": uids}}).to_list(length=limit)
    return [
        {
            "user_id": int(d["user_id"]),
            "first_name": d.get("first_name") or str(d["user_id"]),
            "username": d.get("username"),
            "is_bot": False,
        }
        for d in docs
    ]


# ───────────────────────── ANNOUNCEMENTS ─────────────────────────
async def enable_announcements(chat_id: int, title: str | None = None, username: str | None = None) -> None:
    _ensure_db()
    await announcements_col.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"enabled": True, "title": title or "", "username": username, "updated_at": time.time()}},
        upsert=True,
    )
    _ANN_CACHE.set(int(chat_id), True)


async def disable_announcements(chat_id: int) -> None:
    _ensure_db()
    await announcements_col.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"enabled": False, "updated_at": time.time()}},
        upsert=True,
    )
    _ANN_CACHE.set(int(chat_id), False)


async def is_announcements_enabled(chat_id: int) -> bool:
    _ensure_db()
    hit, val = _ANN_CACHE.get_with_hit(int(chat_id))
    if hit:
        return bool(val)
    doc = await announcements_col.find_one({"chat_id": int(chat_id)}, {"enabled": 1})
    enabled = bool(doc and doc.get("enabled"))
    _ANN_CACHE.set(int(chat_id), enabled)
    return enabled


# ───────────────────────── COUPLE & WAIFU ─────────────────────────
async def get_couple(chat_id: int) -> dict[str, Any] | None:
    _ensure_db()
    return await couples_col.find_one({"chat_id": int(chat_id)})


async def save_couple(
    chat_id: int,
    c1_id: int,
    c1_name: str,
    c2_id: int,
    c2_name: str,
    date_str: str,
) -> None:
    _ensure_db()
    await couples_col.update_one(
        {"chat_id": int(chat_id)},
        {
            "$set": {
                "couple_id": int(c1_id),
                "couple_first_name": c1_name,
                "couple_id_2": int(c2_id),
                "couple_first_name_2": c2_name,
                "date": date_str,
            }
        },
        upsert=True,
    )


async def get_waifu(chat_id: int, user_id: int) -> dict[str, Any] | None:
    _ensure_db()
    return await waifus_col.find_one({"chat_id": int(chat_id), "user_id": int(user_id)})


async def save_waifu(
    chat_id: int,
    user_id: int,
    user_name: str,
    bond: int,
    waifu_id: int,
    waifu_name: str,
    waifu_photo: str | None,
    date_str: str,
) -> None:
    _ensure_db()
    await waifus_col.update_one(
        {"chat_id": int(chat_id), "user_id": int(user_id)},
        {
            "$set": {
                "user_first_name": user_name,
                "bond": int(bond),
                "waifu_id": int(waifu_id),
                "waifu_first_name": waifu_name,
                "waifu_photo": waifu_photo,
                "date": date_str,
            }
        },
        upsert=True,
    )


# ───────────────────────── CUSTOM USER INFO (TAG / BIO) ─────────────────────────
async def save_user_info(
    user_id: int,
    *,
    custom_title: str | None = None,
    custom_bio: str | None = None,
) -> None:
    _ensure_db()
    fields: dict[str, Any] = {"updated_at": time.time()}
    if custom_title is not None:
        fields["custom_title"] = custom_title
    if custom_bio is not None:
        fields["custom_bio"] = custom_bio
    await user_info_col.update_one(
        {"user_id": int(user_id)},
        {"$set": fields},
        upsert=True,
    )


async def get_user_custom_info(user_id: int) -> dict[str, Any] | None:
    _ensure_db()
    return await user_info_col.find_one({"user_id": int(user_id)})


# ───────────────────────── WORDSEEK GAME ─────────────────────────
async def wordseek_get_history(chat_id: int) -> list[str]:
    _ensure_db()
    doc = await wordseek_history.find_one({"chat_id": int(chat_id)}, {"words": 1})
    return list(doc.get("words") or []) if doc else []


async def wordseek_add_history(chat_id: int, word: str) -> None:
    _ensure_db()
    await wordseek_history.update_one(
        {"chat_id": int(chat_id)},
        {"$push": {"words": word}, "$set": {"updated_at": time.time()}},
        upsert=True,
    )


async def wordseek_reset_history(chat_id: int, keep_recent: list[str]) -> None:
    _ensure_db()
    await wordseek_history.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"words": list(keep_recent), "updated_at": time.time()}},
        upsert=True,
    )


async def wordseek_add_score(
    chat_id: int, user_id: int, user_name: str, points: int, length: int
) -> None:
    _ensure_db()
    await wordseek_scores.insert_one(
        {
            "chat_id": int(chat_id),
            "user_id": int(user_id),
            "name": user_name or "Player",
            "points": int(points),
            "length": int(length),
            "ts": time.time(),
        }
    )


def _wordseek_cutoff(tkey: str) -> float | None:
    now = datetime.now(timezone.utc)
    if tkey == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.timestamp()
    if tkey == "week":
        return (now - timedelta(days=7)).timestamp()
    if tkey == "month":
        return (now - timedelta(days=30)).timestamp()
    if tkey == "year":
        return (now - timedelta(days=365)).timestamp()
    return None


async def wordseek_get_leaderboard(
    chat_id: int,
    tkey: str = "all",
    limit: int = 10,
    length: int = 5,
    scope: str = "chat",
) -> list[dict[str, Any]]:
    _ensure_db()
    match: dict[str, Any] = {"length": int(length)}
    if scope == "chat":
        match["chat_id"] = int(chat_id)
    cutoff = _wordseek_cutoff(tkey)
    if cutoff is not None:
        match["ts"] = {"$gte": cutoff}

    pipeline = [
        {"$match": match},
        {"$sort": {"ts": -1}},
        {
            "$group": {
                "_id": "$user_id",
                "name": {"$first": "$name"},
                "score": {"$sum": "$points"},
            }
        },
        {"$sort": {"score": -1}},
        {"$limit": int(limit)},
    ]
    cursor = await wordseek_scores.aggregate(pipeline)
    docs = await cursor.to_list(length=int(limit))
    return [
        {
            "user_id": int(d["_id"]),
            "name": str(d.get("name") or "Unknown"),
            "score": int(d.get("score") or 0),
        }
        for d in docs
    ]


async def wordseek_get_user_score(chat_id: int, user_id: int) -> int:
    _ensure_db()
    pipeline = [
        {"$match": {"chat_id": int(chat_id), "user_id": int(user_id)}},
        {"$group": {"_id": None, "total": {"$sum": "$points"}}},
    ]
    cursor = await wordseek_scores.aggregate(pipeline)
    docs = await cursor.to_list(length=1)
    return int(docs[0]["total"]) if docs else 0


async def wordseek_get_users_count() -> int:
    _ensure_db()
    return int(await users.count_documents({}))


async def wordseek_get_groups_count() -> int:
    _ensure_db()
    return int(await groups.count_documents({}))


# ───────────────────────── JOIN REQUEST & DM VERIFICATION ─────────────────────────
async def join_request_get(chat_id: int) -> bool:
    _ensure_db()
    doc = await join_request_settings.find_one({"chat_id": int(chat_id)}, {"enabled": 1})
    return bool(doc and doc.get("enabled"))


async def join_request_set(chat_id: int, enabled: bool) -> None:
    _ensure_db()
    await join_request_settings.update_one(
        {"chat_id": int(chat_id)},
        {"$set": {"enabled": bool(enabled), "updated_at": time.time()}},
        upsert=True,
    )


async def join_verified_check(user_id: int) -> bool:
    _ensure_db()
    doc = await join_verified_users.find_one({"user_id": int(user_id)}, {"_id": 1})
    return doc is not None


async def join_verified_mark(user_id: int) -> None:
    _ensure_db()
    await join_verified_users.update_one(
        {"user_id": int(user_id)},
        {"$set": {"user_id": int(user_id), "ts": time.time()}},
        upsert=True,
    )


# ───────────────────────── LEGACY NOBARA DB MIGRATION & STARTUP RESTORE ─────────────────────────
_LEGACY_USER_COLS = (
    "YumekoTotalUsers",
    "Users",
    "UserInfo",
    "ImposterUsersInfo",
    "total_users",
    "user_collection",
    "users_collection",
    "served_users",
    "all_users",
    "bot_users",
    "users",
)
_LEGACY_CHAT_COLS = (
    "YumekoTotalChats",
    "CommonChatData",
    "welcome_chats",
    "total_chats",
    "chat_collection",
    "chats_collection",
    "chats",
    "served_chats",
    "all_chats",
    "chat_list",
    "group_collection",
    "groups_collection",
    "groups",
    "chat_settings",
)


def _extract_int_id(doc: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for k in keys:
        val = doc.get(k)
        if isinstance(val, bool) or val is None:
            continue
        if isinstance(val, int):
            return val
        if isinstance(val, str):
            s = val.strip()
            if s.lstrip("-").isdigit():
                return int(s)
    return None


async def _bulk_upsert(col, ops: list[UpdateOne], batch_size: int = 1000) -> int:
    total = 0
    for i in range(0, len(ops), batch_size):
        chunk = ops[i : i + batch_size]
        if not chunk:
            continue
        try:
            await col.bulk_write(chunk, ordered=False)
            total += len(chunk)
        except PyMongoError as e:
            log.warning("bulk_write partial error on %s: %s", col.name, e)
            total += len(chunk)
    return total


async def migrate_from_nobara(
    old_db_name: str | None = None,
    *,
    restore_announcements: bool = False,
) -> dict[str, int]:
    """Fast bulk-restore of legacy users, groups/chats, user_info, gmute & gban.

    Automatically scans BOTH the currently connected DB (in case MONGO_DB was set to the
    previous DB name like 'Nobara') AND OLD_NOBARA_DB if different. Safe & idempotent on
    every boot: skips already-restored user_id/chat_id records and normalizes legacy docs
    that stored IDs under `_id` or `id` instead of `user_id`/`chat_id`.
    """
    _ensure_db()
    t0 = time.perf_counter()
    existing_dbs = set(await _client.list_database_names())
    target_db_name = _db.name

    candidate_names: list[str] = []
    if target_db_name in existing_dbs:
        candidate_names.append(target_db_name)
    src_name = (old_db_name or config.OLD_NOBARA_DB or "").strip()
    if src_name and src_name in existing_dbs and src_name not in candidate_names:
        candidate_names.append(src_name)

    counts = {
        "found": 1 if candidate_names else 0,
        "users": 0,
        "groups": 0,
        "user_info": 0,
        "announcements": 0,
        "gmute": 0,
        "gban": 0,
        "total_users": 0,
        "total_groups": 0,
    }
    if not candidate_names:
        return counts

    # Track already-normalized IDs in target `users` and `groups` so repeated startups are instant
    existing_uids: set[int] = set()
    async for d in users.find({"user_id": {"$type": "number"}}, {"user_id": 1}):
        existing_uids.add(int(d["user_id"]))

    existing_cids: set[int] = set()
    async for d in groups.find({"chat_id": {"$type": "number"}}, {"chat_id": 1}):
        existing_cids.add(int(d["chat_id"]))

    seen_users: dict[int, dict[str, Any]] = {}
    seen_groups: dict[int, dict[str, Any]] = {}
    in_place_user_ops: list[UpdateOne] = []
    in_place_group_ops: list[UpdateOne] = []
    now = time.time()

    for db_name in candidate_names:
        src = _client[db_name]
        src_cols = set(await src.list_collection_names())
        log.info("[restore] scanning DB '%s' collections=%s", db_name, sorted(src_cols))

        # 1. Collect legacy users
        for col_name in _LEGACY_USER_COLS:
            if col_name not in src_cols:
                continue
            same_col = db_name == target_db_name and col_name == "users"
            async for doc in src[col_name].find({}):
                # Handle single-doc array schemas (e.g. {"users": [123, 456]} or {"user_ids": [...]})
                for list_key in ("users", "user_ids"):
                    if isinstance(doc.get(list_key), list):
                        for raw_u in doc[list_key]:
                            uval = None
                            if isinstance(raw_u, int) and not isinstance(raw_u, bool):
                                uval = raw_u
                            elif isinstance(raw_u, str) and raw_u.strip().isdigit():
                                uval = int(raw_u.strip())
                            elif isinstance(raw_u, dict):
                                uval = _extract_int_id(raw_u, ("user_id", "id", "uid", "_id"))
                            if uval is not None and uval > 0 and uval not in existing_uids:
                                seen_users.setdefault(uval, {"user_id": uval, "src": db_name})

                uid = _extract_int_id(doc, ("user_id", "id", "uid", "_id"))
                if uid is None or uid <= 0:
                    continue
                if same_col and isinstance(doc.get("user_id"), int):
                    continue  # already normalized in target `users`
                if same_col and doc.get("user_id") is None:
                    # Normalize in-place when legacy `users` stored Telegram ID in `_id` / `id`
                    uname = str(doc["username"]).lstrip("@") if doc.get("username") else None
                    fname = str(doc.get("first_name") or doc.get("name") or doc.get("full_name") or uid)
                    in_place_user_ops.append(
                        UpdateOne(
                            {"_id": doc["_id"]},
                            {
                                "$set": {
                                    "user_id": uid,
                                    "first_name": fname,
                                    "username": uname,
                                    "username_lower": uname.lower() if uname else None,
                                    "active": True,
                                    "migrated_from": db_name,
                                }
                            },
                        )
                    )
                    existing_uids.add(uid)
                    continue
                if uid in existing_uids:
                    continue
                cur = seen_users.setdefault(uid, {"user_id": uid, "src": db_name})
                fname = doc.get("first_name") or doc.get("name") or doc.get("full_name")
                if fname:
                    cur["first_name"] = str(fname)
                if doc.get("last_name"):
                    cur["last_name"] = str(doc["last_name"])
                if doc.get("username"):
                    cur["username"] = str(doc["username"]).lstrip("@")

        # 2. Collect legacy groups / chats
        for col_name in _LEGACY_CHAT_COLS:
            if col_name not in src_cols:
                continue
            same_col = db_name == target_db_name and col_name == "groups"
            async for doc in src[col_name].find({}):
                # Handle CommonChatData/YumekoTotalChats documents storing a list of chat IDs
                for list_key in ("chats", "chat_ids"):
                    if isinstance(doc.get(list_key), list):
                        for raw_c in doc[list_key]:
                            cval = None
                            if isinstance(raw_c, int) and not isinstance(raw_c, bool):
                                cval = raw_c
                            elif isinstance(raw_c, str) and raw_c.strip().lstrip("-").isdigit():
                                cval = int(raw_c.strip())
                            elif isinstance(raw_c, dict):
                                cval = _extract_int_id(raw_c, ("chat_id", "group_id", "id", "_id"))
                            if cval is not None and cval < 0 and cval not in existing_cids:
                                seen_groups.setdefault(cval, {"chat_id": cval, "title": str(cval), "src": db_name})

                cid = _extract_int_id(doc, ("chat_id", "group_id", "id", "_id"))
                if cid is None or cid >= 0:
                    continue  # groups/supergroups always have negative IDs
                if same_col and isinstance(doc.get("chat_id"), int):
                    continue  # already normalized in target `groups`
                title = str(doc.get("chat_title") or doc.get("title") or doc.get("chat_name") or doc.get("name") or cid)
                uname = str(doc["username"]).lstrip("@") if doc.get("username") else None
                if same_col and doc.get("chat_id") is None:
                    in_place_group_ops.append(
                        UpdateOne(
                            {"_id": doc["_id"]},
                            {
                                "$set": {
                                    "chat_id": cid,
                                    "chat_title": title,
                                    "username": uname,
                                    "active": True,
                                    "migrated_from": db_name,
                                }
                            },
                        )
                    )
                    existing_cids.add(cid)
                    continue
                if cid in existing_cids:
                    continue
                cur = seen_groups.setdefault(cid, {"chat_id": cid, "title": title, "src": db_name})
                if title != str(cid):
                    cur["title"] = title
                if uname:
                    cur["username"] = uname

        # 3. Custom user info (custom_bio / custom_title) — bulk & skip already migrated
        uinfo_ops: list[UpdateOne] = []
        existing_uinfo: set[int] = set()
        async for d in user_info_col.find({"user_id": {"$type": "number"}}, {"user_id": 1}):
            existing_uinfo.add(int(d["user_id"]))
        for col_name in ("UserInfo", "user_info", "user_info_collection"):
            if col_name not in src_cols or (db_name == target_db_name and col_name == "user_info"):
                continue
            async for doc in src[col_name].find({}):
                uid = _extract_int_id(doc, ("user_id", "id", "_id"))
                if uid and uid > 0 and uid not in existing_uinfo and (doc.get("custom_title") or doc.get("custom_bio")):
                    fields: dict[str, Any] = {"updated_at": now}
                    if doc.get("custom_title") is not None:
                        fields["custom_title"] = doc.get("custom_title")
                    if doc.get("custom_bio") is not None:
                        fields["custom_bio"] = doc.get("custom_bio")
                    uinfo_ops.append(UpdateOne({"user_id": uid}, {"$set": fields}, upsert=True))
                    existing_uinfo.add(uid)
        if uinfo_ops:
            counts["user_info"] += await _bulk_upsert(user_info_col, uinfo_ops)

        # 4. Optional: announcements (only when explicitly requested so guards stay OFF by default)
        if restore_announcements:
            for col_name in ("AnnouncementData", "announcements", "announcement_collection"):
                if col_name not in src_cols or (db_name == target_db_name and col_name == "announcements"):
                    continue
                async for doc in src[col_name].find({}):
                    cid = _extract_int_id(doc, ("chat_id", "id", "_id"))
                    if cid and cid < 0 and doc.get("enabled", True):
                        await enable_announcements(cid, doc.get("chat_title") or doc.get("title"), doc.get("username"))
                        counts["announcements"] += 1

        # 5. Global mute & global ban lists (bulk & skip already migrated)
        existing_gmute: set[int] = set()
        async for d in gmute.find({"user_id": {"$type": "number"}}, {"user_id": 1}):
            existing_gmute.add(int(d["user_id"]))
        gmute_ops: list[UpdateOne] = []
        for col_name in ("GMutedUsers", "gmute", "gmute_collection", "gmuted_users"):
            if col_name not in src_cols or (db_name == target_db_name and col_name == "gmute"):
                continue
            async for doc in src[col_name].find({}):
                uid = _extract_int_id(doc, ("user_id", "id", "_id"))
                if uid and uid > 0 and uid not in existing_gmute:
                    gmute_ops.append(
                        UpdateOne(
                            {"user_id": uid},
                            {"$set": {"first_name": doc.get("first_name") or str(uid), "username": doc.get("username"), "muted_at": now}},
                            upsert=True,
                        )
                    )
                    existing_gmute.add(uid)
        if gmute_ops:
            counts["gmute"] += await _bulk_upsert(gmute, gmute_ops)

        existing_gban: set[int] = set()
        async for d in gban.find({"user_id": {"$type": "number"}}, {"user_id": 1}):
            existing_gban.add(int(d["user_id"]))
        gban_ops: list[UpdateOne] = []
        for col_name in ("GBannedUsers", "gban", "gban_collection", "gbanned_users"):
            if col_name not in src_cols or (db_name == target_db_name and col_name == "gban"):
                continue
            async for doc in src[col_name].find({}):
                uid = _extract_int_id(doc, ("user_id", "id", "_id"))
                if uid and uid > 0 and uid not in existing_gban:
                    gban_ops.append(
                        UpdateOne(
                            {"user_id": uid},
                            {
                                "$set": {"first_name": doc.get("first_name") or str(uid), "username": doc.get("username"), "banned_at": now},
                                "$setOnInsert": {"banned_chats": []},
                            },
                            upsert=True,
                        )
                    )
                    existing_gban.add(uid)
        if gban_ops:
            counts["gban"] += await _bulk_upsert(gban, gban_ops)

    # Bulk-write restored users
    user_ops = list(in_place_user_ops)
    for uid, u in seen_users.items():
        uname = u.get("username")
        user_ops.append(
            UpdateOne(
                {"user_id": uid},
                {
                    "$set": {
                        "first_name": u.get("first_name") or str(uid),
                        "last_name": u.get("last_name"),
                        "username": uname,
                        "username_lower": uname.lower() if uname else None,
                        "active": True,
                        "migrated_from": u["src"],
                    },
                    "$setOnInsert": {"created_at": now, "last_seen": now},
                },
                upsert=True,
            )
        )
    if user_ops:
        counts["users"] = await _bulk_upsert(users, user_ops)

    # Bulk-write restored groups
    group_ops = list(in_place_group_ops)
    for cid, g in seen_groups.items():
        group_ops.append(
            UpdateOne(
                {"chat_id": cid},
                {
                    "$set": {
                        "chat_title": g.get("title") or str(cid),
                        "username": g.get("username"),
                        "active": True,
                        "migrated_from": g["src"],
                    },
                    "$setOnInsert": {"added_at": now, "last_active": now},
                },
                upsert=True,
            )
        )
    if group_ops:
        counts["groups"] = await _bulk_upsert(groups, group_ops)

    counts["total_users"] = int(await users.count_documents({}))
    counts["total_groups"] = int(await groups.count_documents({}))
    elapsed = time.perf_counter() - t0
    non_sys_dbs = sorted(d for d in existing_dbs if d not in ("admin", "local", "config"))
    log.info(
        "[restore] DBs=%s (server_dbs=%s) -> restored +%d users (total %d), +%d groups (total %d) in %.2fs",
        candidate_names,
        non_sys_dbs,
        counts["users"],
        counts["total_users"],
        counts["groups"],
        counts["total_groups"],
        elapsed,
    )
    return counts
