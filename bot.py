"""Main entrypoint for the Group Defender Bot (PTB v22 + Local MongoDB + Max-Tier Flood Guard)."""
from __future__ import annotations

import logging
import sys

from telegram import BotCommand, Update
from telegram.constants import ChatType
from telegram.ext import Application, ApplicationBuilder, ContextTypes, MessageHandler, filters

import config
import database as dbase
from cache import TTLCache
from modules import (
    admin,
    alive,
    announcements,
    anonverify,
    antiflood,
    backup,
    broadcast,
    cleancommand,
    couple,
    defender,
    filters_mod,
    fonts,
    fun,
    global_actions,
    guardian,
    locks,
    logchannel,
    music,
    nightmode,
    nsfw,
    panels,
    purge,
    request as request_mod,
    roleassign,
    snipe,
    startlogs,
    stats,
    tagall,
    updatepost,
    uploader,
    userinfo,
    welcome,
    wordfilter,
    wordseek,
)
from resilience import RATE_LIMITER, global_error_handler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)-14s | %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
log = logging.getLogger("bot")

# Deduplicate user/group DB upserts for 5 minutes so 100k msg/min doesn't flood MongoDB writes
_TRACKED_USERS = TTLCache(maxsize=60000, ttl=300.0)
_TRACKED_GROUPS = TTLCache(maxsize=20000, ttl=300.0)
_TRACKED_PAIRS = TTLCache(maxsize=100000, ttl=600.0)


async def _track_users_and_groups(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """TTL-throttled tracker populating users, groups, and user_chats in MongoDB."""
    user = update.effective_user
    chat = update.effective_chat
    try:
        if user and not user.is_bot and user.id not in _TRACKED_USERS:
            _TRACKED_USERS.set(user.id, True)
            await dbase.add_user(user.id, user.first_name, user.username)
        if chat and chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            if chat.id not in _TRACKED_GROUPS:
                _TRACKED_GROUPS.set(chat.id, True)
                await dbase.upsert_group(chat.id, chat.title, chat.username)
            if user and not user.is_bot:
                pair = (user.id, chat.id)
                if pair not in _TRACKED_PAIRS:
                    _TRACKED_PAIRS.set(pair, True)
                    await dbase.track_user_chat(user.id, chat.id)
    except Exception as e:
        log.debug("tracker error: %s", e)


async def _post_init(app: Application) -> None:
    await dbase.init_db()
    if config.AUTO_RESTORE_LEGACY:
        try:
            res = await dbase.migrate_from_nobara(config.OLD_NOBARA_DB)
            log.info("Startup DB restore result: %s", res)
        except Exception as e:
            log.warning("Startup DB restore failed: %s", e)

    me = await app.bot.get_me()
    app.bot_data["me"] = me
    log.info("Logged in as @%s (id=%s)", me.username, me.id)

    await global_actions.load_global_caches()
    await guardian.restore_pending_deletions(app)
    await nightmode.start(app)
    await backup.start(app)

    # Register slash commands with Telegram menu (broadcast, startlogs, snipe stay hidden)
    all_cmds = [
        ("start", "Open Rich Panel dashboard"),
        ("help", "Browse command directory"),
        ("settings", "Open Group Defender settings panel"),
        *alive.COMMANDS,
        *stats.COMMANDS,
        *userinfo.COMMANDS,
        *admin.COMMANDS,
        *guardian.COMMANDS,
        *nsfw.COMMANDS,
        *wordfilter.COMMANDS,
        *antiflood.COMMANDS,
        *locks.COMMANDS,
        *defender.COMMANDS,
        *purge.COMMANDS,
        *filters_mod.COMMANDS,
        *welcome.COMMANDS,
        *request_mod.COMMANDS,
        *announcements.COMMANDS,
        *nightmode.COMMANDS,
        *cleancommand.COMMANDS,
        *logchannel.COMMANDS,
        *couple.COMMANDS,
        *fun.COMMANDS,
        *wordseek.COMMANDS,
        *music.COMMANDS,
        *uploader.COMMANDS,
        *tagall.COMMANDS,
        *fonts.COMMANDS,
        *roleassign.COMMANDS,
    ]
    seen: set[str] = set()
    bot_commands: list[BotCommand] = []
    for name, desc in all_cmds:
        if name not in seen:
            seen.add(name)
            bot_commands.append(BotCommand(name, desc[:256]))
    try:
        await app.bot.set_my_commands(bot_commands[:100])
    except Exception as e:
        log.warning("set_my_commands failed: %s", e)


async def _post_shutdown(app: Application) -> None:
    await nightmode.stop(app)
    await backup.stop(app)
    await dbase.close_db()
    log.info("Background tasks stopped and database closed cleanly.")


def build_application(token: str | None = None) -> Application:
    bot_token = (token or config.BOT_TOKEN).strip()
    if not bot_token:
        raise SystemExit(
            "BOT_TOKEN is missing. Copy .env.example to .env and set BOT_TOKEN before running."
        )

    app = (
        ApplicationBuilder()
        .token(bot_token)
        .rate_limiter(RATE_LIMITER)
        .concurrent_updates(config.CONCURRENT_UPDATES)
        .connection_pool_size(config.HTTP_POOL_SIZE)
        .pool_timeout(30.0)
        .read_timeout(20.0)
        .write_timeout(20.0)
        .connect_timeout(15.0)
        .get_updates_connection_pool_size(16)
        .get_updates_read_timeout(30.0)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )

    # Global max-tier error handler
    app.add_error_handler(global_error_handler)

    # Register all modules (each watcher owns a strictly disjoint handler group)
    panels.register(app)
    anonverify.register(app)
    alive.register(app)
    stats.register(app)
    roleassign.register(app)
    snipe.register(app)
    broadcast.register(app)
    startlogs.register(app)
    updatepost.register(app)
    backup.register(app)
    admin.register(app)
    antiflood.register(app)
    filters_mod.register(app)
    nightmode.register(app)
    global_actions.register(app)
    guardian.register(app)
    wordfilter.register(app)
    defender.register(app)
    locks.register(app)
    purge.register(app)
    nsfw.register(app)
    welcome.register(app)
    request_mod.set_start_handler(panels.start_cmd)
    request_mod.register(app)
    announcements.register(app)
    couple.register(app)
    fun.register(app)
    wordseek.register(app)
    music.register(app)
    uploader.register(app)
    tagall.register(app)
    userinfo.register(app)
    fonts.register(app)
    logchannel.register(app)
    cleancommand.register(app)

    # TTL-throttled user & group tracker
    app.add_handler(MessageHandler(filters.ALL, _track_users_and_groups), group=config.TRACKER_GROUP)
    return app


def main() -> None:
    app = build_application()
    log.info(
        "Starting %s (PTB polling, concurrent_updates=%d, pool=%d)...",
        config.BOT_NAME,
        config.CONCURRENT_UPDATES,
        config.HTTP_POOL_SIZE,
    )
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
