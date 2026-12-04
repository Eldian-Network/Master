"""Main entrypoint for the Group Defender Bot (PTB v22 + Local MongoDB + Max-Tier Flood Guard)."""
from __future__ import annotations

import asyncio
import logging
import sys
import time
from contextlib import suppress
from datetime import datetime, timedelta, timezone

from telegram import BotCommand, Update, __version__ as PTB_VERSION
from telegram.constants import ChatType
from telegram.error import BadRequest, TelegramError
from telegram.ext import Application, ApplicationBuilder, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from cache import TTLCache
from common import esc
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
    instagram,
    locks,
    logchannel,
    music,
    nightmode,
    nsfw,
    panels,
    purge,
    quotly,
    request as request_mod,
    roleassign,
    snipe,
    startlogs,
    stats,
    stickers,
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
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("bot")

# Deduplicate user/group DB upserts for 5 minutes so 100k msg/min doesn't flood MongoDB writes
_TRACKED_USERS = TTLCache(maxsize=60000, ttl=300.0)
_TRACKED_GROUPS = TTLCache(maxsize=20000, ttl=300.0)
_TRACKED_PAIRS = TTLCache(maxsize=100000, ttl=600.0)
_BOOT_TIME: float = time.time()
IST = timezone(timedelta(hours=5, minutes=30), "IST")


def _now_ist() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M:%S %p IST")


def _fmt_uptime(secs: float) -> str:
    total = max(0, int(secs))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, s = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    parts.append(f"{s}s")
    return " ".join(parts)


async def _log_lifecycle(app: Application, title: str, body: str, fallback_emoji: str = "✨") -> None:
    """Send a Rich Panel bot lifecycle event (Start / Restart / Stop) to LOG_CHANNEL."""
    if not config.LOG_CHANNEL:
        return
    try:
        await rp.send_panel(
            app,
            config.LOG_CHANNEL,
            rp.quick_panel(title, body, fallback_emoji=fallback_emoji, include_footer=True),
        )
    except Exception as e:
        log.warning("Failed sending lifecycle log (%s) to LOG_CHANNEL %s: %s", title, config.LOG_CHANNEL, e)


async def _forward_dm_to_owners(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Forward every private message received by the bot as-is to all Owner IDs' DM."""
    if not config.FORWARD_DM_TO_OWNER:
        return
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or chat.type != ChatType.PRIVATE:
        return
    if user and (user.is_bot or user.id in config.OWNERS):
        return
    for owner_id in sorted(config.OWNERS):
        if owner_id == chat.id:
            continue
        try:
            await ctx.bot.forward_message(
                chat_id=owner_id,
                from_chat_id=chat.id,
                message_id=msg.message_id,
            )
        except BadRequest:
            with suppress(TelegramError):
                await ctx.bot.copy_message(
                    chat_id=owner_id,
                    from_chat_id=chat.id,
                    message_id=msg.message_id,
                )
        except TelegramError as e:
            log.debug("DM forward to owner %s failed: %s", owner_id, e)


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
    global _BOOT_TIME
    _BOOT_TIME = time.time()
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
    restart_state = await backup.start(app)

    # Log Start or Restart event in LOG_CHANNEL
    users_cnt = groups_cnt = 0
    with suppress(Exception):
        users_cnt = await dbase.count_users()
        groups_cnt = await dbase.count_groups()

    if restart_state:
        took = float(restart_state.get("took") or 0.0)
        by_name = restart_state.get("by_name")
        by_id = restart_state.get("by_id")
        pull_note = restart_state.get("pull_note") or ""
        body = (
            f"• <b>Bot:</b> @{esc(me.username or '')} (<code>{me.id}</code>)\n"
            f"• <b>Reboot Time:</b> <code>{took:.1f}s</code>\n"
            f"• <b>Database:</b> <b>{users_cnt:,}</b> users • <b>{groups_cnt:,}</b> groups\n"
            f"• <b>Time:</b> <code>{_now_ist()}</code>"
        )
        if by_name or by_id:
            body += f"\n• <b>Triggered By:</b> {esc(by_name or str(by_id))} (<code>{by_id}</code>)"
        if pull_note:
            body += f"\n• <b>Git:</b> <code>{esc(pull_note)}</code>"
        await _log_lifecycle(app, f"{config.BOT_NAME} Restarted", body, fallback_emoji="✨")
    else:
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        body = (
            f"• <b>Bot:</b> @{esc(me.username or '')} (<code>{me.id}</code>)\n"
            f"• <b>Database:</b> <b>{users_cnt:,}</b> users • <b>{groups_cnt:,}</b> groups\n"
            f"• <b>Runtime:</b> <code>Python {py_ver} • PTB {PTB_VERSION}</code>\n"
            f"• <b>Time:</b> <code>{_now_ist()}</code>"
        )
        await _log_lifecycle(app, f"{config.BOT_NAME} Started", body, fallback_emoji="✨")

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
        *stickers.COMMANDS,
        *quotly.COMMANDS,
        *instagram.COMMANDS,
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
    me = app.bot_data.get("me")
    uname = f"@{esc(me.username)}" if me and getattr(me, "username", None) else esc(config.BOT_NAME)
    stop_body = (
        f"• <b>Bot:</b> {uname}\n"
        f"• <b>Uptime:</b> <code>{_fmt_uptime(time.time() - _BOOT_TIME)}</code>\n"
        f"• <b>Time:</b> <code>{_now_ist()}</code>"
    )
    with suppress(Exception):
        await asyncio.wait_for(
            _log_lifecycle(app, f"{config.BOT_NAME} Stopped", stop_body, fallback_emoji="🔥"),
            timeout=5.0,
        )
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
    stickers.register(app)
    quotly.register(app)
    instagram.register(app)
    uploader.register(app)
    tagall.register(app)
    userinfo.register(app)
    fonts.register(app)
    logchannel.register(app)
    cleancommand.register(app)

    # Forward every private DM received by the bot as-is to Owner IDs
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & ~filters.UpdateType.EDITED, _forward_dm_to_owners),
        group=config.DM_FORWARD_GROUP,
    )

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
