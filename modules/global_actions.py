"""Global Actions (GMute / GBan) watcher and owner/dev commands for PTB + MongoDB."""
from __future__ import annotations

import asyncio
import html
import logging

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from common import F, T, dual_command, is_bot_owner, is_dev, mention, resolve_target, say

log = logging.getLogger("global_actions")

HELP_TXT = (
    "<b>🌍 Global Actions (Owner / Dev)</b>\n"
    "Enforce global mutes and global bans across every group managed by the bot.\n\n"
    "<b>Owner Commands:</b>\n"
    "• <code>/gmute</code> (reply, ID, or @username) — globally mute a user (auto-deletes all messages)\n"
    "• <code>/ungmute</code> — remove a user from global mute\n"
    "• <code>/gmuted</code> — list all globally muted users\n"
    "• <code>/gban</code> (reply, ID, or @username) — globally ban across all groups\n"
    "• <code>/ungban</code> — remove global ban &amp; unban from recorded groups\n"
    "• <code>/gbanned</code> — list all globally banned users\n\n"
    "<b>Dev Commands:</b>\n"
    "• <code>/ungmuteall</code> — clear all globally muted users\n"
    "• <code>/ungbanall</code> — clear all globally banned users"
)

COMMANDS = [
    ("gmute", "Globally mute a user (Owner)"),
    ("ungmute", "Globally unmute a user (Owner)"),
    ("gmuted", "List globally muted users (Owner)"),
    ("gban", "Globally ban a user (Owner)"),
    ("ungban", "Globally unban a user (Owner)"),
    ("gbanned", "List globally banned users (Owner)"),
    ("ungmuteall", "Clear all global mutes (Dev)"),
    ("ungbanall", "Clear all global bans (Dev)"),
]

# Fast in-memory caches kept in sync with MongoDB so every-message checks are O(1)
_gmuted_ids: set[int] = set()
_gbanned_ids: set[int] = set()
_cache_loaded: bool = False


async def load_global_caches() -> None:
    global _cache_loaded
    try:
        m_users = await dbase.get_all_gmuted_users()
        b_users = await dbase.get_all_gbanned_users()
        _gmuted_ids.clear()
        _gmuted_ids.update(int(u["user_id"]) for u in m_users)
        _gbanned_ids.clear()
        _gbanned_ids.update(int(u["user_id"]) for u in b_users)
        _cache_loaded = True
        log.info(
            "[global] loaded caches: %d gmuted, %d gbanned",
            len(_gmuted_ids),
            len(_gbanned_ids),
        )
    except Exception as e:
        log.warning("[global] failed to preload caches: %s", e)


async def _check_gbanned(user_id: int) -> bool:
    if _cache_loaded:
        return user_id in _gbanned_ids
    return await dbase.is_user_gbanned(user_id)


async def _check_gmuted(user_id: int) -> bool:
    if _cache_loaded:
        return user_id in _gmuted_ids
    return await dbase.is_user_gmuted(user_id)


# ───────────────────────── WATCHER ─────────────────────────
async def gmute_gban_watcher(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if is_bot_owner(user.id) or is_dev(user.id):
        return

    # 1. Globally banned check
    if await _check_gbanned(user.id):
        try:
            await ctx.bot.ban_chat_member(chat.id, user.id)
            await dbase.save_banned_chats(user.id, chat.id)
            try:
                await ctx.bot.delete_message(chat.id, msg.message_id)
            except TelegramError:
                pass
            try:
                await rp.send_panel(
                    ctx,
                    chat.id,
                    rp.quick_panel(
                        "Globally Banned User Removed",
                        f"{mention(user.id, user.first_name)} has been globally banned and removed from this group.\n"
                        f"If you believe this is an error, appeal by contacting support: {config.SUPPORT_CHAT}.",
                        buttons=[
                            rp.row(
                                rp.btn(
                                    "Support",
                                    url=config.SUPPORT_URL,
                                    style="primary",
                                    icon=config.MAIN_SUPPORT_EMOJI_ID,
                                )
                            )
                        ],
                        fallback_emoji="🌍",
                    ),
                )
            except TelegramError:
                pass
            try:
                await rp.send_panel(
                    ctx,
                    user.id,
                    rp.quick_panel(
                        "Global Ban Notice",
                        f"You have been globally banned from all groups managed by this bot.\n"
                        f"If you believe this is an error, please contact support: {config.SUPPORT_CHAT}.",
                        buttons=[
                            rp.row(
                                rp.btn(
                                    "Appeal / Support",
                                    url=config.SUPPORT_URL,
                                    style="primary",
                                    icon=config.MAIN_SUPPORT_EMOJI_ID,
                                )
                            )
                        ],
                        fallback_emoji="🚫",
                    ),
                )
            except TelegramError:
                pass
        except TelegramError:
            pass
        return

    # 2. Globally muted check
    if await _check_gmuted(user.id):
        try:
            await ctx.bot.delete_message(chat.id, msg.message_id)
        except TelegramError:
            pass


# ───────────────────────── DEV MASS COMMANDS ─────────────────────────
async def ungmute_all_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_dev(user.id):
        return
    try:
        status_msg = await say(ctx, chat.id, T("<blockquote>⚡ <b>Initiating Global Unmute...</b></blockquote>"), reply_to=msg.message_id)
        gmuted_users = await dbase.get_all_gmuted_users()
        if not gmuted_users:
            await status_msg.edit_text(T("<blockquote>✅ <b>No globally muted users found!</b></blockquote>"), parse_mode=ParseMode.HTML)
            return
        await status_msg.edit_text(T("<blockquote>🚦 <b>Starting Mass Unmute...</b></blockquote>"), parse_mode=ParseMode.HTML)
        await asyncio.sleep(1)
        deleted_count = await dbase.remove_all_gmuted_users()
        _gmuted_ids.clear()
        await status_msg.edit_text(
            T(
                f"<blockquote>🌍 <b>Global Unmute Complete!</b>\n\n"
                f"• Total accounts freed: <code>{deleted_count}</code>\n"
                f"• Operation status: Success ✅</blockquote>"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ <b>Critical Error!</b>\nError: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)


async def ungban_all_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_dev(user.id):
        return
    try:
        status_msg = await say(ctx, chat.id, T("<blockquote>⚡ <b>Initiating Global Unban...</b></blockquote>"), reply_to=msg.message_id)
        gbanned_users = await dbase.get_all_gbanned_users()
        original_count = len(gbanned_users)
        if original_count == 0:
            await status_msg.edit_text(T("<blockquote>✅ <b>No globally banned users found!</b></blockquote>"), parse_mode=ParseMode.HTML)
            return
        await status_msg.edit_text(T("<blockquote>🚦 <b>Starting Mass Unban...</b></blockquote>"), parse_mode=ParseMode.HTML)
        await asyncio.sleep(1)
        await status_msg.edit_text(T("<blockquote>🔓 <b>Unbanning accounts...</b></blockquote>"), parse_mode=ParseMode.HTML)
        await asyncio.sleep(1)
        deleted_count = await dbase.remove_all_gbanned_users()
        _gbanned_ids.clear()
        await status_msg.edit_text(
            T(
                f"<blockquote>🌍 <b>Global Unban Complete!</b>\n\n"
                f"• Total accounts unbanned: <code>{deleted_count}</code>\n"
                f"• Previous restriction count: <code>{original_count}</code>\n"
                f"• Operation status: Success ✅</blockquote>"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ <b>Critical Error!</b>\nError: <code>{html.escape(str(e))}</code></blockquote>"), reply_to=msg.message_id)


# ───────────────────────── OWNER GMUTE / GBAN COMMANDS ─────────────────────────
async def gmute_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Please provide a valid user ID, @username, or reply to a user.</blockquote>"), reply_to=msg.message_id)
        return
    if is_bot_owner(target.id) or is_dev(target.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Cannot globally mute a bot owner/dev.</blockquote>"), reply_to=msg.message_id)
        return
    if await dbase.is_user_gmuted(target.id):
        await say(ctx, chat.id, T(f"<blockquote><code>{html.escape(target.first_name)}</code> is already globally muted.</blockquote>"), reply_to=msg.message_id)
        return
    status_msg = await say(ctx, chat.id, T(f"<blockquote>🔇 Muting <code>{html.escape(target.first_name)}</code> globally...</blockquote>"), reply_to=msg.message_id)
    await dbase.add_to_gmute(target.id, target.first_name, target.username)
    _gmuted_ids.add(target.id)
    await status_msg.edit_text(
        T(f"<blockquote>✅ {mention(target.id, target.first_name)} (<code>{target.id}</code>) has been <b>globally muted</b>.</blockquote>"),
        parse_mode=ParseMode.HTML,
    )


async def ungmute_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Please provide a valid user ID, @username, or reply to a user.</blockquote>"), reply_to=msg.message_id)
        return
    if not await dbase.is_user_gmuted(target.id):
        await say(ctx, chat.id, T(f"<blockquote><code>{html.escape(target.first_name)}</code> is not globally muted.</blockquote>"), reply_to=msg.message_id)
        return
    status_msg = await say(ctx, chat.id, T(f"<blockquote>🔊 Unmuting <code>{html.escape(target.first_name)}</code> globally...</blockquote>"), reply_to=msg.message_id)
    await dbase.remove_from_gmute(target.id)
    _gmuted_ids.discard(target.id)
    await status_msg.edit_text(
        T(f"<blockquote>✅ {mention(target.id, target.first_name)} (<code>{target.id}</code>) has been <b>globally unmuted</b>.</blockquote>"),
        parse_mode=ParseMode.HTML,
    )


async def gban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Please provide a valid user ID, @username, or reply to a user.</blockquote>"), reply_to=msg.message_id)
        return
    if is_bot_owner(target.id) or is_dev(target.id):
        await say(ctx, chat.id, T("<blockquote>⚠️ Cannot globally ban a bot owner/dev.</blockquote>"), reply_to=msg.message_id)
        return
    if await dbase.is_user_gbanned(target.id):
        await say(ctx, chat.id, T(f"<blockquote><code>{html.escape(target.first_name)}</code> is already globally banned.</blockquote>"), reply_to=msg.message_id)
        return
    status_msg = await say(ctx, chat.id, T(f"<blockquote>🌍 Banning <code>{html.escape(target.first_name)}</code> globally...</blockquote>"), reply_to=msg.message_id)
    await dbase.add_to_gban(target.id, target.first_name, target.username)
    _gbanned_ids.add(target.id)

    common_chats = await dbase.get_common_chat_ids(target.id)
    banned_count = 0
    for cid in common_chats:
        try:
            await ctx.bot.ban_chat_member(cid, target.id)
            await dbase.save_banned_chats(target.id, cid)
            banned_count += 1
        except TelegramError as e:
            log.debug("[gban] failed to ban %s in %s: %s", target.id, cid, e)

    await status_msg.edit_text(
        T(
            f"<blockquote>✅ {mention(target.id, target.first_name)} (<code>{target.id}</code>) "
            f"has been <b>globally banned</b> across <b>{banned_count}</b> chat(s).</blockquote>"
        ),
        parse_mode=ParseMode.HTML,
    )


async def ungban_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>Please provide a valid user ID, @username, or reply to a user.</blockquote>"), reply_to=msg.message_id)
        return
    if not await dbase.is_user_gbanned(target.id):
        await say(ctx, chat.id, T(f"<blockquote><code>{html.escape(target.first_name)}</code> is not globally banned.</blockquote>"), reply_to=msg.message_id)
        return
    status_msg = await say(ctx, chat.id, T(f"<blockquote>🔓 Unbanning <code>{html.escape(target.first_name)}</code> globally...</blockquote>"), reply_to=msg.message_id)
    banned_chats = await dbase.get_banned_chats(target.id)
    await dbase.remove_from_gban(target.id)
    _gbanned_ids.discard(target.id)

    unbanned_count = 0
    for cid in banned_chats:
        try:
            await ctx.bot.unban_chat_member(cid, target.id)
            unbanned_count += 1
        except TelegramError as e:
            log.debug("[ungban] failed to unban %s in %s: %s", target.id, cid, e)

    await status_msg.edit_text(
        T(
            f"<blockquote>✅ {mention(target.id, target.first_name)} (<code>{target.id}</code>) "
            f"has been <b>globally unbanned</b> from <b>{unbanned_count}</b> chat(s).</blockquote>"
        ),
        parse_mode=ParseMode.HTML,
    )


async def list_gmuted_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    users = await dbase.get_all_gmuted_users()
    body = (
        "\n".join(f"• {html.escape(u.get('first_name', 'User'))} — <code>{u['user_id']}</code>" for u in users[:50])
        if users
        else "No globally muted users."
    )
    if len(users) > 50:
        body += f"\n…and {len(users) - 50} more"
    panel = rp.quick_panel(
        f"Globally Muted Users ({len(users)})",
        body,
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        fallback_emoji="🔇",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def list_gbanned_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    users = await dbase.get_all_gbanned_users()
    body = (
        "\n".join(f"• {html.escape(u.get('first_name', 'User'))} — <code>{u['user_id']}</code>" for u in users[:50])
        if users
        else "No globally banned users."
    )
    if len(users) > 50:
        body += f"\n…and {len(users) - 50} more"
    panel = rp.quick_panel(
        f"Globally Banned Users ({len(users)})",
        body,
        buttons=[rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID))],
        fallback_emoji="🌍",
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


def register(app):
    dual_command(app, "gmute", gmute_cmd)
    dual_command(app, "ungmute", ungmute_cmd)
    dual_command(app, "gmuted", list_gmuted_cmd)
    dual_command(app, "gban", gban_cmd)
    dual_command(app, "ungban", ungban_cmd)
    dual_command(app, "gbanned", list_gbanned_cmd)
    dual_command(app, "ungmuteall", ungmute_all_cmd)
    dual_command(app, "ungbanall", ungban_all_cmd)
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.ALL, gmute_gban_watcher),
        group=config.GLOBAL_ACTION_WATCHER_GROUP,
    )
