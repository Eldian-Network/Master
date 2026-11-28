"""High-speed Purge module: /purge, /spurge, /del, /dly (100-message chunks + RetryAfter backoff)."""
from __future__ import annotations

import asyncio
import logging

from telegram import ChatMemberAdministrator, ChatMemberOwner, Update
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, ContextTypes, MessageHandler, filters

import config
from common import T, anon_guard, esc, is_anon_admin, is_bot_owner

log = logging.getLogger("purge")

HELP_TXT = (
    "<b>🧹 Purge &amp; Fast Delete</b>\n\n"
    "• <code>/purge</code> (or <code>.purge</code>) — reply to start message to bulk-delete up to here (chunks of 100).\n"
    "• <code>/spurge</code> (or <code>.spurge</code>) — silent purge (no confirmation note).\n"
    "• <code>/del</code> / <code>/dly</code> — delete the replied message and command."
)

COMMANDS = [
    ("purge", "Purge messages from replied message to this command"),
    ("spurge", "Silent purge (no confirmation note)"),
    ("del", "Delete the replied message"),
]

CHUNK = 100


def divide_chunks(items: list, n: int = 100):
    for i in range(0, len(items), n):
        yield items[i : i + n]


def _secs(retry_after) -> float:
    return float(retry_after.total_seconds()) if hasattr(retry_after, "total_seconds") else float(retry_after)


async def auto_delete_msg(ctx: ContextTypes.DEFAULT_TYPE, message, delay: float = 10):
    await asyncio.sleep(delay)
    try:
        await ctx.bot.delete_message(message.chat_id, message.message_id)
    except Exception:
        pass


async def _warn(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, text: str, delay: float = 5):
    m = await ctx.bot.send_message(chat_id, T(f"<blockquote>{text}</blockquote>"), parse_mode=ParseMode.HTML)
    asyncio.create_task(auto_delete_msg(ctx, m, delay))


async def check_purge_permissions(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    chat = update.effective_chat
    user = update.effective_user

    if not is_anon_admin(update) and not (user and is_bot_owner(user.id)):
        try:
            member = await chat.get_member(user.id)
        except Exception as e:
            log.warning("purge: get_member(user) failed: %s", e)
            return False
        if not isinstance(member, (ChatMemberOwner, ChatMemberAdministrator)):
            await _warn(ctx, chat.id, "You need to be an admin to use this command.")
            return False
        if isinstance(member, ChatMemberAdministrator) and not member.can_delete_messages:
            await _warn(ctx, chat.id, "You don't have the 'Delete Messages' right.")
            return False

    try:
        bot_member = await chat.get_member(ctx.bot.id)
    except Exception as e:
        log.warning("purge: get_member(bot) failed: %s", e)
        return False
    if not isinstance(bot_member, (ChatMemberOwner, ChatMemberAdministrator)):
        await _warn(ctx, chat.id, "I need to be an admin to delete messages.")
        return False
    if isinstance(bot_member, ChatMemberAdministrator) and not bot_member.can_delete_messages:
        await _warn(ctx, chat.id, "I don't have the 'Delete Messages' right. Please promote me.")
        return False
    return True


async def _single_delete(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, mid: int) -> bool:
    for _ in range(5):
        try:
            await ctx.bot.delete_message(chat_id, mid)
            return True
        except RetryAfter as e:
            await asyncio.sleep(_secs(e.retry_after) + 0.5)
        except Forbidden:
            raise
        except BadRequest:
            return False
        except TelegramError:
            await asyncio.sleep(0.5)
    return False


async def _delete_chunk(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, chunk: list[int]):
    for _ in range(5):
        try:
            await ctx.bot.delete_messages(chat_id, chunk)
            return
        except RetryAfter as e:
            await asyncio.sleep(_secs(e.retry_after) + 1)
        except AttributeError:
            for mid in chunk:
                await _single_delete(ctx, chat_id, mid)
            return
        except BadRequest:
            for mid in chunk:
                await _single_delete(ctx, chat_id, mid)
            return
        except Forbidden:
            raise
        except TelegramError:
            await asyncio.sleep(0.5)


async def _run_purge(update: Update, ctx: ContextTypes.DEFAULT_TYPE, silent: bool):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type != ChatType.SUPERGROUP:
        await msg.reply_text(T("<blockquote>Cannot purge messages in a basic group.</blockquote>"), parse_mode=ParseMode.HTML)
        return
    if not msg.reply_to_message:
        m = await msg.reply_text(T("<blockquote>Reply to a message to start purging.</blockquote>"), parse_mode=ParseMode.HTML)
        asyncio.create_task(auto_delete_msg(ctx, m, 5))
        return
    if not await check_purge_permissions(update, ctx):
        return

    message_ids = list(range(msg.reply_to_message.message_id, msg.message_id))
    try:
        for chunk in divide_chunks(message_ids, CHUNK):
            await _delete_chunk(ctx, chat.id, chunk)
            await asyncio.sleep(0.05)
    except Forbidden:
        await msg.reply_text(
            T("<blockquote>Cannot delete all messages. Messages may be older than 48h or I lack delete rights.</blockquote>"),
            parse_mode=ParseMode.HTML,
        )
        return
    except TelegramError as e:
        log.warning("purge failed: %s", e)
        return

    if silent:
        await _single_delete(ctx, chat.id, msg.message_id)
        return

    note = await ctx.bot.send_message(
        chat.id,
        T(f"<blockquote>🧹 Purged <code>{len(message_ids)}</code> Messages in {esc(chat.title or 'this chat')}!</blockquote>"),
        parse_mode=ParseMode.HTML,
    )
    asyncio.create_task(auto_delete_msg(ctx, note, 10))
    asyncio.create_task(auto_delete_msg(ctx, msg, 10))


async def purge_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _run_purge(update, ctx, silent=False)


async def spurge_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _run_purge(update, ctx, silent=True)


async def del_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if chat.type == ChatType.PRIVATE:
        await msg.reply_text(T("<blockquote>This command works only in groups.</blockquote>"), parse_mode=ParseMode.HTML)
        return
    if not msg.reply_to_message:
        m = await msg.reply_text(T("<blockquote>Reply to a message to delete it.</blockquote>"), parse_mode=ParseMode.HTML)
        asyncio.create_task(auto_delete_msg(ctx, m, 5))
        return
    if not await check_purge_permissions(update, ctx):
        return
    try:
        res = await _single_delete(ctx, chat.id, msg.reply_to_message.message_id)
        await _single_delete(ctx, chat.id, msg.message_id)
    except Forbidden:
        await _warn(ctx, chat.id, "I don't have the 'Delete Messages' right.")
        return
    if not res:
        await _warn(ctx, chat.id, "I can't delete that message (older than 48h or protected service message).")


def register(app: Application):
    app.add_handler(
        MessageHandler(
            filters.Regex(r"^[./]purge(?:@\w+)?$") & filters.ChatType.GROUPS,
            anon_guard(purge_cmd, right="delete_messages"),
            block=False,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.Regex(r"^[./]spurge(?:@\w+)?$") & filters.ChatType.GROUPS,
            anon_guard(spurge_cmd, right="delete_messages"),
            block=False,
        )
    )
    app.add_handler(
        MessageHandler(
            filters.Regex(r"^[./](?:del|dly)(?:@\w+)?$") & filters.ChatType.GROUPS,
            anon_guard(del_cmd, right="delete_messages"),
            block=False,
        )
    )
