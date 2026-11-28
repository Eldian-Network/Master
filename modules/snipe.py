"""Snipe command (/snipe) — Bot Staff (Jonin+/Owner) direct message/copy sender."""
from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from common import T, dual_command, esc, say
from modules.roleassign import is_jonin

COMMANDS: list[tuple[str, str]] = []  # staff-only hidden command


async def snipe_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_jonin(user.id):
        return

    raw = (msg.text or "").strip()
    parts = raw.split(maxsplit=2)
    if len(parts) < 2:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Usage: <code>/snipe &lt;chat_id&gt; &lt;text&gt;</code> or reply to a message with <code>/snipe &lt;chat_id&gt;</code>.</blockquote>"),
            reply_to=msg.message_id,
        )
        return

    target_chat = parts[1]
    if target_chat.lstrip("-").isdigit():
        target_chat = int(target_chat)

    try:
        if msg.reply_to_message:
            await ctx.bot.copy_message(
                chat_id=target_chat,
                from_chat_id=chat.id,
                message_id=msg.reply_to_message.message_id,
                reply_markup=msg.reply_to_message.reply_markup,
            )
            await say(ctx, chat.id, T(f"<blockquote>✅ Replied message sent to <code>{esc(target_chat)}</code>.</blockquote>"), reply_to=msg.message_id)
        else:
            if len(parts) < 3:
                await say(ctx, chat.id, T("<blockquote>Please provide message text to send.</blockquote>"), reply_to=msg.message_id)
                return
            await ctx.bot.send_message(chat_id=target_chat, text=parts[2])
            await say(ctx, chat.id, T(f"<blockquote>✅ Message sent to <code>{esc(target_chat)}</code>.</blockquote>"), reply_to=msg.message_id)
    except Exception as e:
        await say(ctx, chat.id, T(f"<blockquote>❌ Snipe failed: <code>{esc(e)}</code></blockquote>"), reply_to=msg.message_id)


def register(app):
    dual_command(app, "snipe", snipe_cmd, group_only=False)
