"""Couple of the Day (/couple, 'Nibba Nibbi') & Waifu of the Day (/waifu, 'Waifuu')."""
from __future__ import annotations

import logging
import random
import re
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.constants import ChatType, ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError
from telegram.ext import ContextTypes, MessageHandler, filters

import database as dbase
import replies
from common import T, dual_command, mention, say

log = logging.getLogger("couple")

IST = timezone(timedelta(hours=5, minutes=30), "IST")
TIME_FMT = "%Y-%m-%d %H:%M:%S"

SPECIAL_OWNER_ID = 7392339658
SPECIAL_FEMALE_ID = 8107397304
SPECIAL_FEMALE_NAME = "𝐂ᴏʟᴅ 𝐂ᴏғғᴇᴇ"
SPECIAL_OWNER_NAME = "𝐒ᴜɴɢ 𝐉ɪɴᴡᴏᴏ"

IMAGE_URLS = [
    "https://files.catbox.moe/5zsvmu.jpg",
    "https://files.catbox.moe/wte8ko.jpg",
    "https://files.catbox.moe/uy4ydt.jpg",
    "https://files.catbox.moe/37uyq0.jpg",
    "https://files.catbox.moe/gikzhy.jpg",
]

HELP_TXT = (
    "<b>💞 Couple &amp; Waifu</b>\n\n"
    "• <code>/couple</code> (or <code>Nibba Nibbi</code>) — randomly selects the Couple of the Day (24h).\n"
    "• <code>/waifu</code> (or <code>Waifuu</code>) — picks your Waifu of the Day with bond percentage (24h)."
)

COMMANDS = [
    ("couple", "Select Couple of the Day in this group"),
    ("waifu", "Find your Waifu of the Day with bond %"),
]


async def _collect_group_humans(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> list[dict]:
    """Gather human group members from MongoDB user_chats merged with group admins."""
    by_id: dict[int, dict] = {}
    try:
        for m in await dbase.get_group_members_from_db(chat_id, limit=250):
            if not m.get("is_bot") and m.get("first_name"):
                by_id[m["user_id"]] = m
    except Exception:
        pass
    try:
        admins = await ctx.bot.get_chat_administrators(chat_id)
        for a in admins:
            if not a.user.is_bot and a.user.first_name:
                by_id[a.user.id] = {
                    "user_id": a.user.id,
                    "first_name": a.user.first_name,
                    "username": a.user.username,
                    "is_bot": False,
                }
    except TelegramError:
        pass
    return list(by_id.values())


async def _safe_send_photo(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, photo: str, caption: str, reply_to: int | None = None):
    try:
        await ctx.bot.send_photo(chat_id, photo=photo, caption=caption, parse_mode=ParseMode.HTML)
    except (Forbidden, RetryAfter):
        return
    except TelegramError:
        try:
            await say(ctx, chat_id, caption, reply_to=reply_to)
        except TelegramError:
            pass


def _couple_caption(m1: str, m2: str) -> str:
    return (
        f"<blockquote>🎀  𝒞❁𝓊𝓅𝓁𝑒 ❀𝒻 𝒯𝒽𝑒 𝒟𝒶𝓎  🎀\n"
        f"╭──────────────\n"
        f"┊•➢ {m1} + {m2} = 💞\n"
        f"╰───•➢♡</blockquote>"
    )


def _waifu_caption(user_m: str, waifu_m: str, bond: int) -> str:
    return (
        f"<blockquote>✨ <b>{user_m}'s Today's Waifu</b> ✨\n"
        f"╭──────────────\n"
        f"┊•➢ {waifu_m}\n"
        f"┊•➢ <b>Bond Percentage:</b> <code>{bond}%</code>\n"
        f"╰───•➢♡</blockquote>"
    )


async def couple_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    img_url = random.choice(IMAGE_URLS)

    if user.id == SPECIAL_OWNER_ID:
        cap = _couple_caption(mention(SPECIAL_OWNER_ID, user.first_name), mention(SPECIAL_FEMALE_ID, SPECIAL_FEMALE_NAME))
        await _safe_send_photo(ctx, chat.id, img_url, cap, msg.message_id)
        return

    if user.id == SPECIAL_FEMALE_ID:
        cap = _couple_caption(mention(SPECIAL_FEMALE_ID, SPECIAL_FEMALE_NAME), mention(SPECIAL_OWNER_ID, SPECIAL_OWNER_NAME))
        await _safe_send_photo(ctx, chat.id, img_url, cap, msg.message_id)
        return

    now = datetime.now(IST)
    existing = await dbase.get_couple(chat.id)
    if existing and existing.get("date"):
        try:
            dt = datetime.strptime(existing["date"], TIME_FMT).replace(tzinfo=IST)
            if now - dt < timedelta(hours=24):
                cap = _couple_caption(
                    mention(existing["couple_id"], existing["couple_first_name"]),
                    mention(existing["couple_id_2"], existing["couple_first_name_2"]),
                )
                await _safe_send_photo(ctx, chat.id, img_url, cap, msg.message_id)
                return
        except Exception:
            pass

    humans = await _collect_group_humans(ctx, chat.id)
    if len(humans) < 2:
        await say(ctx, chat.id, f"<blockquote>{replies.pick('couple_not_enough')}</blockquote>", reply_to=msg.message_id)
        return

    c1, c2 = random.sample(humans, 2)
    await dbase.save_couple(
        chat.id,
        c1["user_id"], c1["first_name"],
        c2["user_id"], c2["first_name"],
        now.strftime(TIME_FMT),
    )
    cap = _couple_caption(mention(c1["user_id"], c1["first_name"]), mention(c2["user_id"], c2["first_name"]))
    await _safe_send_photo(ctx, chat.id, img_url, cap, msg.message_id)


async def waifu_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return

    user_m = mention(user)

    if user.id == SPECIAL_OWNER_ID:
        await say(ctx, chat.id, _waifu_caption(user_m, mention(SPECIAL_FEMALE_ID, SPECIAL_FEMALE_NAME), 100), reply_to=msg.message_id)
        return

    if user.id == SPECIAL_FEMALE_ID:
        await say(ctx, chat.id, _waifu_caption(user_m, mention(SPECIAL_OWNER_ID, SPECIAL_OWNER_NAME), 100), reply_to=msg.message_id)
        return

    now = datetime.now(IST)
    existing = await dbase.get_waifu(chat.id, user.id)
    if existing and existing.get("date"):
        try:
            dt = datetime.strptime(existing["date"], TIME_FMT).replace(tzinfo=IST)
            if now - dt < timedelta(hours=24):
                cap = _waifu_caption(user_m, mention(existing["waifu_id"], existing["waifu_first_name"]), int(existing.get("bond", 50)))
                if existing.get("waifu_photo"):
                    await _safe_send_photo(ctx, chat.id, existing["waifu_photo"], cap, msg.message_id)
                else:
                    await say(ctx, chat.id, cap, reply_to=msg.message_id)
                return
        except Exception:
            pass

    humans = [h for h in await _collect_group_humans(ctx, chat.id) if h["user_id"] != user.id]
    if not humans:
        await say(ctx, chat.id, T("<blockquote>Couldn't find any eligible waifu for you yet — let more people chat!</blockquote>"), reply_to=msg.message_id)
        return

    chosen = random.choice(humans)
    waifu_photo = None
    try:
        photos = await ctx.bot.get_user_profile_photos(chosen["user_id"], limit=1)
        if photos.total_count > 0 and photos.photos:
            waifu_photo = photos.photos[0][-1].file_id
    except TelegramError:
        waifu_photo = None

    bond = random.randint(1, 100)
    await dbase.save_waifu(
        chat.id,
        user.id, user.first_name or str(user.id),
        bond,
        chosen["user_id"], chosen["first_name"],
        waifu_photo,
        now.strftime(TIME_FMT),
    )
    cap = _waifu_caption(user_m, mention(chosen["user_id"], chosen["first_name"]), bond)
    if waifu_photo:
        await _safe_send_photo(ctx, chat.id, waifu_photo, cap, msg.message_id)
    else:
        await say(ctx, chat.id, cap, reply_to=msg.message_id)


def register(app):
    dual_command(app, "couple", couple_cmd, group_only=True)
    dual_command(app, "waifu", waifu_cmd, group_only=True)
    app.add_handler(MessageHandler(filters.Regex(re.compile(r"^Nibba Nibbi$", re.I)) & filters.ChatType.GROUPS, couple_cmd))
    app.add_handler(MessageHandler(filters.Regex(re.compile(r"^Waifuu$", re.I)) & filters.ChatType.GROUPS, waifu_cmd))
