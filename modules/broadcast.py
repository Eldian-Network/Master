"""Hidden owner-only broadcast (not in help/menu): reply to any message with /broadcast
(or .broadcast) and it is sent to every active group and user. Dead targets (blocked /
kicked) are marked inactive in MongoDB so later broadcasts skip them.

Optional scope arguments:
  /broadcast          -> all active groups + users (groups first, then users)
  /broadcast groups   -> active groups only
  /broadcast users    -> active users only
"""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated, Forbidden, RetryAfter, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, mention, say

log = logging.getLogger("broadcast")

BROADCAST_OWNER_IDS: set[int] = set(config.OWNERS) | set(config.DEVS) | {config.BOT_OWNER_ID}
PAUSE = 0.05                 # sleep after every send (flood safety)
EDIT_EVERY = 50              # refresh the status panel every N targets
NOFWD_ABORT_STREAK = 5       # abort if this many targets IN A ROW say "can't be forwarded/copied"
USE_COPY = True              # True = copy_message (keeps buttons via reply_markup, no "Forwarded from" tag)
COMMANDS: list[tuple[str, str]] = []  # hidden -> not in "/" menu, not in help pages

_DEAD_HINTS = (
    "chat not found",
    "user not found",
    "peer_id_invalid",
    "user_is_deactivated",
    "chat_write_forbidden",
    "have no rights to send",
    "not enough rights to send",
    "group chat was deactivated",
    "chat_restricted",
)
_SOURCE_HINTS = (
    "message to forward not found",
    "message to copy not found",
    "message_id_invalid",
)
_NOFWD_HINTS = ("can't be forwarded", "can't be copied")


class _Abort(Exception):
    """Raised when the replied message itself can't be sent (so every send would fail)."""


def _secs(v) -> float:
    """RetryAfter.retry_after is an int or timedelta -> seconds."""
    return v.total_seconds() if hasattr(v, "total_seconds") else float(v)


async def _send(ctx: ContextTypes.DEFAULT_TYPE, target: int, from_chat: int, msg_id: int, markup=None):
    if USE_COPY:
        await ctx.bot.copy_message(target, from_chat, msg_id, reply_markup=markup)
    else:
        await ctx.bot.forward_message(target, from_chat, msg_id)


async def _forward(
    ctx: ContextTypes.DEFAULT_TYPE,
    target: int,
    col: str,
    from_chat: int,
    msg_id: int,
    markup=None,
) -> str:
    """Send once (retry once on flood-wait). Returns 'ok' | 'fail' | 'dead' | 'nofwd'."""
    for attempt in (1, 2):
        try:
            await _send(ctx, target, from_chat, msg_id, markup)
            return "ok"
        except RetryAfter as e:
            if attempt == 2:
                return "fail"
            await asyncio.sleep(_secs(e.retry_after) + 1)
        except BadRequest as e:
            s = str(e).lower()
            if any(h in s for h in _SOURCE_HINTS):
                log.warning("[broadcast] ABORT target=%s col=%s err=%s", target, col, e)
                raise _Abort(str(e))
            if any(h in s for h in _NOFWD_HINTS):
                log.warning("[broadcast] target=%s col=%s nofwd: %s", target, col, e)
                return "nofwd"
            if any(h in s for h in _DEAD_HINTS):
                log.warning("[broadcast] target=%s col=%s dead: %s", target, col, e)
                await dbase.mark_broadcast_dead(col, target)
                return "dead"
            log.warning("[broadcast] target=%s col=%s BadRequest: %s", target, col, e)
            return "fail"
        except ChatMigrated as e:
            log.warning("[broadcast] %s migrated to %s", target, e.new_chat_id)
            try:
                await dbase.migrate_group_id(target, e.new_chat_id)
            except Exception:
                pass
            try:
                await _send(ctx, e.new_chat_id, from_chat, msg_id, markup)
                return "ok"
            except TelegramError as e2:
                log.warning("[broadcast] migrated target %s failed: %s", e.new_chat_id, e2)
                return "fail"
        except Forbidden as e:
            log.warning("[broadcast] target=%s col=%s forbidden: %s", target, col, e)
            await dbase.mark_broadcast_dead(col, target)
            return "dead"
        except TelegramError as e:
            log.warning("[broadcast] %s failed: %s", target, e)
            return "fail"
    return "fail"


def _progress_panel(done: int, total: int, sent: int, failed: int, dead: int) -> rp.RichPanel:
    pct = int((done / total) * 100) if total else 0
    return rp.RichPanel(
        blocks=[
            rp.quote("Broadcasting...", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📡"),
            rp.para(
                f"• Processed: <code>{done}/{total}</code> (<b>{pct}%</b>)\n"
                f"• Sent: <code>{sent}</code> • Failed: <code>{failed}</code>\n"
                f"• Marked Inactive: <code>{dead}</code>"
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
) -> rp.RichPanel:
    head = "Broadcast Stopped ❌" if reason else "Broadcast Complete ✅"
    body = (
        f"• Processed: <code>{done}/{total}</code>\n"
        f"• Sent: <code>{sent}</code>\n"
        f"• Failed: <code>{failed}</code>\n"
        f"• Marked Inactive: <code>{dead}</code>"
    )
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
        try:
            await rp.edit_message_panel(ctx.bot, chat_id, msg_id, panel)
            return
        except TelegramError:
            pass
    html_text, markup = panel.to_html_and_markup()
    try:
        await status.edit_text(html_text, parse_mode=ParseMode.HTML, reply_markup=markup)
    except TelegramError:
        pass


async def _run(
    ctx: ContextTypes.DEFAULT_TYPE,
    status,
    owner,
    from_chat: int,
    msg_id: int,
    targets: list[tuple[str, int]],
    markup=None,
):
    """Background worker: loops over targets, reports progress, shows final stats."""
    total, done, sent, failed, dead = len(targets), 0, 0, 0, 0
    streak = 0
    reason: str | None = None
    try:
        for col, tid in targets:
            if ctx.application.bot_data.get("broadcast_cancel"):
                reason = "cancelled by owner"
                break
            res = await _forward(ctx, tid, col, from_chat, msg_id, markup)
            done += 1
            if res == "ok":
                sent += 1
                streak = 0
            else:
                failed += 1
                dead += int(res == "dead")
                streak = streak + 1 if res == "nofwd" else 0
                if streak >= NOFWD_ABORT_STREAK:
                    raise _Abort(
                        f"message can't be forwarded/copied ({NOFWD_ABORT_STREAK} targets in a row)"
                    )
            await asyncio.sleep(PAUSE)
            if done % EDIT_EVERY == 0:
                await _edit_status(ctx, status, _progress_panel(done, total, sent, failed, dead))
    except _Abort as e:
        reason = str(e)
    except Exception:
        log.exception("[broadcast] crashed")
        reason = "unexpected error, check logs"
    finally:
        ctx.application.bot_data["broadcast_running"] = False
        ctx.application.bot_data["broadcast_cancel"] = False

    await _edit_status(ctx, status, _final_panel(owner, done, total, sent, failed, dead, reason))


async def broadcast_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    # 1) owner check — silently ignore everyone else
    if not msg or not chat or not user or user.id not in BROADCAST_OWNER_IDS:
        return
    # 2) must reply to the message that should be broadcast
    src = msg.reply_to_message
    if not src:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to the message you want to broadcast with <code>/broadcast</code> (or <code>/broadcast groups|users</code>).</blockquote>"),
            reply_to=msg.message_id,
        )
        return
    # 3) one broadcast at a time
    if ctx.application.bot_data.get("broadcast_running"):
        await say(
            ctx,
            chat.id,
            T("<blockquote>A broadcast is already running, wait for it to finish.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    scope = (ctx.args[0].lower() if ctx.args else "all")
    targets: list[tuple[str, int]] = []
    if scope in ("all", "groups", "chats", "-g"):
        chats = await dbase.get_broadcast_chats()
        targets.extend(("chats", c) for c in chats)
    if scope in ("all", "users", "-u"):
        users = await dbase.get_broadcast_users()
        targets.extend(("users", u) for u in users)

    if not targets:
        await say(ctx, chat.id, T("<blockquote>No active users or chats found.</blockquote>"), reply_to=msg.message_id)
        return

    ctx.application.bot_data["broadcast_running"] = True
    ctx.application.bot_data["broadcast_cancel"] = False

    status = await rp.send_panel(
        ctx,
        chat.id,
        _progress_panel(0, len(targets), 0, 0, 0),
        reply_to=msg.message_id,
    )
    ctx.application.create_task(
        _run(ctx, status, user, chat.id, src.message_id, targets, src.reply_markup)
    )


async def broadcast_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    if qy.from_user.id not in BROADCAST_OWNER_IDS:
        await qy.answer("Owner only.", show_alert=True)
        return
    if qy.data == "bcast:cancel":
        ctx.application.bot_data["broadcast_cancel"] = True
        await qy.answer("Stopping broadcast...")
        return
    await qy.answer()


def register(app):
    dual_command(app, "broadcast", broadcast_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(broadcast_cb, pattern=r"^bcast:"))
