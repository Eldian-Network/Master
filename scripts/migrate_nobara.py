"""Migrate legacy Nobara MongoDB database (total_users, user_collection, total_chats, etc.)
into the new Group Defender Bot MongoDB database.

Usage:
    .venv/bin/python scripts/migrate_nobara.py
    .venv/bin/python scripts/migrate_nobara.py --source-db Nobara --target-db group_defender_bot --uri mongodb://localhost:27017
    .venv/bin/python scripts/migrate_nobara.py --dry-run
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# Allow running from repo root or scripts/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import database as dbase
from pymongo import AsyncMongoClient


async def dry_run_inspect(uri: str, source_db: str) -> None:
    client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000)
    try:
        dbs = await client.list_database_names()
        if source_db not in dbs:
            print(f"[dry-run] Database '{source_db}' not found on {uri}. Available DBs: {dbs}")
            return
        src = client[source_db]
        cols = await src.list_collection_names()
        print(f"[dry-run] Found database '{source_db}' with collections:")
        for c in sorted(cols):
            cnt = await src[c].count_documents({})
            print(f"  - {c}: {cnt} document(s)")
    finally:
        await client.close()


async def run_migration(uri: str, source_db: str, target_db: str, dry_run: bool) -> None:
    if dry_run:
        await dry_run_inspect(uri, source_db)
        return

    await dbase.init_db(uri=uri, db_name=target_db)
    try:
        res = await dbase.migrate_from_nobara(source_db)
        if not res.get("found"):
            print(f"Legacy database '{source_db}' was not found on {uri}.")
            return
        print(f"Successfully migrated '{source_db}' -> '{target_db}':")
        for k in ("users", "groups", "user_info", "announcements", "gmute", "gban"):
            print(f"  - {k}: {res.get(k, 0)}")
    finally:
        await dbase.close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="Migrate legacy Nobara MongoDB data into Group Defender Bot.")
    parser.add_argument("--uri", default=config.MONGO_URI, help="MongoDB URI (default from .env / localhost)")
    parser.add_argument("--source-db", default=config.OLD_NOBARA_DB, help="Old database name (default: Nobara)")
    parser.add_argument("--target-db", default=config.MONGO_DB, help="New database name (default: group_defender_bot)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect old database collections without writing")
    args = parser.parse_args()
    asyncio.run(run_migration(args.uri, args.source_db, args.target_db, args.dry_run))


if __name__ == "__main__":
    main()
