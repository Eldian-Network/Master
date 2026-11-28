"""Welcome, Goodbye, Group Rules & Bot Permissions module (Rose-style buttons + Rich greetings)."""
from __future__ import annotations

import logging
import re
import time

from telegram import ReplyParameters
from telegram.constants import ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ChatJoinRequestHandler,
    ChatMemberHandler,
    MessageHandler,
    filters,
)

import config
import database as dbase
from common import (
    T,
    anon_guard,
    dual_command,
    esc,
    extract_rich_buttons,
    get_member,
    get_rich_message,
    map_strings,
    markup_from_rows,
    mention,
    parse_button_rows,
    perm_report,
    q,
    require_admin,
    rights_of,
    say,
    send_rich,
    send_with_fallback,
    tag_missing,
)

log = logging.getLogger("welcome")

cfg_get = dbase.cfg_get
cfg_set = dbase.cfg_set

HELP_TXT = (
    "<b>✦ Greetings — Welcome, Goodbye &amp; Rules</b>\n\n"
    "• <code>/setwelcome</code> (or <code>.setwelcome</code>) — reply to a message or type text\n"
    "• <code>/welcome</code> — status + preview • <code>on|off</code>\n"
    "• <code>/resetwelcome</code> • <code>/cleanwelcome on|off</code>\n"
    "• <code>/setgoodbye</code> • <code>/goodbye on|off</code> • <code>/resetgoodbye</code> • <code>/cleangoodbye on|off</code>\n"
    "• <code>/setrules</code> • <code>/rules</code> • <code>/botperms</code>\n\n"
    "<b>Fillings:</b> <code>{first} {last} {fullname} {username} {mention} {id} {chatname} {count} {chatid} {botuser}</code>\n\n"
    "<b>Buttons:</b> <code>[Label](buttonurl://https://link.com:same:primary)</code>"
)

COMMANDS = [
    ("setwelcome", "Set welcome message"),
    ("welcome", "Welcome status / on / off"),
    ("resetwelcome", "Reset welcome"),
    ("cleanwelcome", "Delete old welcome messages"),
    ("setgoodbye", "Set goodbye message"),
    ("goodbye", "Goodbye status / on / off"),
    ("resetgoodbye", "Reset goodbye"),
    ("cleangoodbye", "Delete old goodbye messages"),
    ("setrules", "Set group rules"),
    ("rules", "Show group rules"),
    ("botperms", "Inspect bot admin permissions in this chat"),
]

DEFAULT_WELCOME = {
    "type": "text",
    "file_id": None,
    "text": "<blockquote>Welcome {first}, enjoy your stay here! ✨</blockquote>",
}

DEFAULT_GOODBYE = {
    "type": "text",
    "file_id": None,
    "text": "<blockquote>Sad to see you leaving {first}. Take care!</blockquote>",
}

_DEDUP_SECONDS = 60


def is_member_status(status) -> bool:
    return status in ("member", "administrator", "creator")


def is_inside_chat(member) -> bool:
    status = member.status
    if is_member_status(status):
        return True
    if status == "restricted":
        return bool(getattr(member, "is_member", False))
    return False


def already_processed(ctx, chat_id: int, user_id: int, kind: str = "join") -> bool:
    seen = ctx.application.bot_data.setdefault("welcome_processed_members", {})
    now = time.time()
    key = (chat_id, user_id, kind)
    last = seen.get(key)
    if last is not None and now - last < _DEDUP_SECONDS:
        return True
    if len(seen) >= 4000:
        for k in [k for k, t in seen.items() if now - t >= _DEDUP_SECONDS]:
            seen.pop(k, None)
    seen[key] = now
    return False


def forget_processed(ctx, chat_id: int, user_id: int, kind: str = "join") -> None:
    seen = ctx.application.bot_data.get("welcome_processed_members")
    if isinstance(seen, dict):
        seen.pop((chat_id, user_id, kind), None)


def media_of(m):
    if m.photo:
        return "photo", m.photo[-1].file_id
    if m.video:
        return "video", m.video.file_id
    if m.animation:
        return "animation", m.animation.file_id
    if m.sticker:
        return "sticker", m.sticker.file_id
    if m.document:
        return "document", m.document.file_id
    return "text", None


def extract(msg, cmd: str):
    src = msg.reply_to_message
    if src:
        rich = get_rich_message(src)
        if rich:
            return {
                "type": "rich",
                "file_id": None,
                "text": "",
                "rich": rich,
                "src_chat": src.chat_id,
                "src_msg": src.message_id,
            }
        kind, fid = media_of(src)
        text = src.text_html if src.text else (src.caption_html or "")
    else:
        kind, fid = media_of(msg)
        raw = msg.text_html if msg.text else (msg.caption_html or "")
        text = re.sub(rf"^[/.]{cmd}(@\w+)?\s*", "", raw or "", flags=re.I)

    text = (text or "").strip()
    if kind == "text" and not text:
        return None
    return {"type": kind, "file_id": fid, "text": text}


def render_plain(tpl: str, user, chat, count, botuser) -> str:
    rep = {
        "{first}": user.first_name or "",
        "{last}": user.last_name or "",
        "{fullname}": user.full_name or "",
        "{username}": f"@{user.username}" if user.username else (user.full_name or str(user.id)),
        "{mention}": user.full_name or str(user.id),
        "{id}": str(user.id),
        "{chatname}": chat.title or "",
        "{count}": str(count),
        "{chatid}": str(chat.id),
        "{botuser}": botuser or "",
    }
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    return tpl


def render(tpl: str, user, chat, count, botuser) -> str:
    rep = {
        "{first}": esc(user.first_name or ""),
        "{last}": esc(user.last_name or ""),
        "{fullname}": esc(user.full_name or ""),
        "{username}": f"@{esc(user.username)}" if user.username else mention(user),
        "{mention}": mention(user),
        "{id}": str(user.id),
        "{chatname}": esc(chat.title or ""),
        "{count}": str(count),
        "{chatid}": str(chat.id),
        "{botuser}": botuser or "",
    }
    for k, v in rep.items():
        tpl = tpl.replace(k, v)
    return tpl


async def _send_greeting(ctx, chat, user, w: dict, fallback: str):
    try:
        count = await ctx.bot.get_chat_member_count(chat.id)
    except TelegramError:
        count = "?"

    me = ctx.application.bot_data.get("me")
    botuser = me.username if me else ""

    if w.get("type") == "rich":
        row = dict(w)
        row["rich"] = map_strings(
            w.get("rich") or {},
            lambda t: render_plain(t, user, chat, count, botuser),
        )
        rich_obj, found = extract_rich_buttons(row["rich"])
        row["rich"] = rich_obj
        return await send_rich(ctx.bot, chat.id, row, markup_from_rows(found))

    raw = render(w.get("text") or "", user, chat, count, botuser)
    text, rows = parse_button_rows(raw)
    kind = w.get("type", "text")
    fid = w.get("file_id")
    sticker_msg = None

    async def _send(parse_mode, kb):
        nonlocal sticker_msg
        cap = text or None
        if kind == "photo":
            return await ctx.bot.send_photo(chat.id, fid, caption=cap, parse_mode=parse_mode, reply_markup=kb)
        if kind == "video":
            return await ctx.bot.send_video(chat.id, fid, caption=cap, parse_mode=parse_mode, reply_markup=kb)
        if kind == "animation":
            return await ctx.bot.send_animation(chat.id, fid, caption=cap, parse_mode=parse_mode, reply_markup=kb)
        if kind == "document":
            return await ctx.bot.send_document(chat.id, fid, caption=cap, parse_mode=parse_mode, reply_markup=kb)
        if kind == "sticker":
            if sticker_msg is None:
                sticker_msg = await ctx.bot.send_sticker(chat.id, fid)
            if text:
                await ctx.bot.send_message(chat.id, text, parse_mode=parse_mode, reply_markup=kb)
            return sticker_msg
        return await ctx.bot.send_message(chat.id, text or fallback, parse_mode=parse_mode, reply_markup=kb)

    async def _attempt(kb):
        nonlocal text
        try:
            return await _send(ParseMode.HTML, kb)
        except BadRequest as e:
            err = str(e).lower()
            if "caption" in err and "long" in err:
                text = re.sub(r"<[^>]+>", "", text)[:1000] + "..."
                return await _send(None, kb)
            if "parse" in err or "entities" in err:
                return await _send(None, kb)
            raise

    return await send_with_fallback(_attempt, rows)


async def send_welcome(ctx, chat, user, cfg):
    return await _send_greeting(ctx, chat, user, cfg.get("welcome") or DEFAULT_WELCOME, "Welcome!")


async def send_goodbye(ctx, chat, user, cfg):
    return await _send_greeting(ctx, chat, user, cfg.get("goodbye") or DEFAULT_GOODBYE, "Goodbye!")


# ───────────────────────── COMMANDS ─────────────────────────
async def setwelcome_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    data = extract(msg, "setwelcome")
    if not data:
        await say(
            ctx,
            chat.id,
            T("<blockquote>Reply to a message with <code>/setwelcome</code> or write text after it.</blockquote>"),
            reply_to=msg.message_id,
        )
        return
    await dbase.save_welcome(chat.id, data)
    await cfg_set(chat.id, welcome_on=True)
    cfg = await cfg_get(chat.id)
    try:
        await send_welcome(ctx, chat, msg.from_user, cfg)
        prev = "<blockquote>" + T("✅ New welcome set") + "</blockquote>"
    except TelegramError as e:
        prev = "<blockquote>" + T("⚠ Saved, but preview failed:") + f" {esc(e)}</blockquote>"
    await say(ctx, chat.id, prev, reply_to=msg.message_id)


async def welcome_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    cfg = await cfg_get(chat.id)
    arg = ctx.args[0].lower() if ctx.args else ""
    if arg in ("on", "off", "yes", "no"):
        val = arg in ("on", "yes")
        await cfg_set(chat.id, welcome_on=val)
        await say(ctx, chat.id, T(f"<blockquote>Welcome messages are now <b>{'ON ✅' if val else 'OFF ❌'}</b>.</blockquote>"), reply_to=msg.message_id)
        return
    w = cfg.get("welcome") or DEFAULT_WELCOME
    status = T(
        f"<blockquote><b>Welcome Settings</b>\n"
        f"• Welcome: {'ON ✅' if cfg.get('welcome_on', False) else 'OFF ❌'}\n"
        f"• Clean welcome: {'ON ✅' if cfg.get('clean_welcome') else 'OFF ❌'}\n"
        f"• Message type: {w.get('type', 'text')}</blockquote>"
    )
    await say(ctx, chat.id, status, reply_to=msg.message_id)
    try:
        await send_welcome(ctx, chat, msg.from_user, cfg)
    except TelegramError as e:
        await say(ctx, chat.id, T(f"<blockquote>Preview failed: {esc(e)}</blockquote>"))


async def resetwelcome_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    await dbase.reset_welcome(chat.id)
    await say(ctx, chat.id, T("<blockquote>Welcome reset to default ✅</blockquote>"), reply_to=msg.message_id)


async def _toggle(update, ctx, key: str, label: str, cmd: str):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    arg = ctx.args[0].lower() if ctx.args else ""
    cfg = await cfg_get(chat.id)
    if arg not in ("on", "off", "yes", "no"):
        cur = "ON ✅" if cfg.get(key) else "OFF ❌"
        await say(ctx, chat.id, T(f"<blockquote>{label} is currently {cur}.\nUsage: <code>/{cmd} on|off</code></blockquote>"), reply_to=msg.message_id)
        return
    val = arg in ("on", "yes")
    if val:
        bm = await get_member(ctx, chat.id, ctx.bot.id)
        if not rights_of(bm)["delete_messages"]:
            await tag_missing(ctx, chat.id, msg.from_user, ["Delete Messages"], msg.message_id)
            return
    await cfg_set(chat.id, **{key: val})
    await say(ctx, chat.id, T(f"<blockquote>{label} is now <b>{'ON ✅' if val else 'OFF ❌'}</b>.</blockquote>"), reply_to=msg.message_id)


async def cleanwelcome_cmd(update, ctx):
    await _toggle(update, ctx, "clean_welcome", "Clean welcome", "cleanwelcome")


async def setgoodbye_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    data = extract(msg, "setgoodbye")
    if not data:
        await say(ctx, chat.id, T("<blockquote>Reply to a message with <code>/setgoodbye</code> or write text after it.</blockquote>"), reply_to=msg.message_id)
        return
    await cfg_set(chat.id, goodbye=data)
    cfg = await cfg_get(chat.id)
    try:
        await send_goodbye(ctx, chat, msg.from_user, cfg)
        prev = "<blockquote>" + T("✅ New goodbye set") + "</blockquote>"
    except TelegramError as e:
        prev = "<blockquote>" + T("⚠ Saved, but preview failed:") + f" {esc(e)}</blockquote>"
    await say(ctx, chat.id, prev, reply_to=msg.message_id)


async def goodbye_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    cfg = await cfg_get(chat.id)
    arg = ctx.args[0].lower() if ctx.args else ""
    if arg in ("on", "off", "yes", "no"):
        val = arg in ("on", "yes")
        await cfg_set(chat.id, goodbye_on=val)
        await say(ctx, chat.id, T(f"<blockquote>Goodbye messages are now <b>{'ON ✅' if val else 'OFF ❌'}</b>.</blockquote>"), reply_to=msg.message_id)
        return
    w = cfg.get("goodbye") or DEFAULT_GOODBYE
    status = T(
        f"<blockquote><b>Goodbye Settings</b>\n"
        f"• Goodbye: {'ON ✅' if cfg.get('goodbye_on', False) else 'OFF ❌'}\n"
        f"• Clean goodbye: {'ON ✅' if cfg.get('clean_goodbye') else 'OFF ❌'}\n"
        f"• Message type: {w.get('type', 'text')}</blockquote>"
    )
    await say(ctx, chat.id, status, reply_to=msg.message_id)


async def resetgoodbye_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    await dbase.reset_goodbye(chat.id)
    await say(ctx, chat.id, T("<blockquote>Goodbye reset to default ✅</blockquote>"), reply_to=msg.message_id)


async def cleangoodbye_cmd(update, ctx):
    await _toggle(update, ctx, "clean_goodbye", "Clean goodbye", "cleangoodbye")


async def setrules_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx, "change_info"):
        return
    data = extract(msg, "setrules")
    if not data or not data["text"]:
        await say(ctx, chat.id, T("<blockquote>Reply to a text message with <code>/setrules</code> or write rules after it.</blockquote>"), reply_to=msg.message_id)
        return
    await cfg_set(chat.id, rules=data["text"])
    await say(ctx, chat.id, T("<blockquote>Rules saved ✅ Members can use <code>/rules</code>.</blockquote>"), reply_to=msg.message_id)


async def rules_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg:
        return
    if chat.type == ChatType.PRIVATE:
        await say(ctx, chat.id, T("<blockquote>Use this command in a group.</blockquote>"))
        return
    cfg = await cfg_get(chat.id)
    if not cfg.get("rules"):
        await say(ctx, chat.id, T("<blockquote>No rules set yet. Admins can use <code>/setrules</code>.</blockquote>"), reply_to=msg.message_id)
        return
    text, rows = parse_button_rows(cfg["rules"])

    async def _send_rules(kb):
        return await ctx.bot.send_message(
            chat.id,
            q(text),
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
        )

    await send_with_fallback(_send_rules, rows)


async def botperms_cmd(update, ctx):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not await require_admin(update, ctx):
        return
    await say(ctx, chat.id, await perm_report(ctx, chat), reply_to=msg.message_id)


# ───────────────────────── EVENT HANDLERS ─────────────────────────
async def process_new_member(ctx, chat, user):
    cfg = await cfg_get(chat.id)
    if not cfg.get("welcome_on", False):
        return
    if already_processed(ctx, chat.id, user.id, "join"):
        return
    if cfg.get("clean_welcome") and cfg.get("last_welcome"):
        try:
            await ctx.bot.delete_message(chat.id, cfg["last_welcome"])
        except TelegramError:
            pass
    try:
        sent = await send_welcome(ctx, chat, user, cfg)
        if getattr(sent, "message_id", None):
            await cfg_set(chat.id, last_welcome=sent.message_id)
    except TelegramError as e:
        forget_processed(ctx, chat.id, user.id, "join")
        log.warning("welcome failed in %s for %s: %s", chat.id, user.id, e)


async def process_left_member(ctx, chat, user):
    if user.id == ctx.bot.id:
        return
    cfg = await cfg_get(chat.id)
    if not cfg.get("goodbye_on", False):
        return
    if already_processed(ctx, chat.id, user.id, "bye"):
        return
    if cfg.get("clean_goodbye") and cfg.get("last_goodbye"):
        try:
            await ctx.bot.delete_message(chat.id, cfg["last_goodbye"])
        except TelegramError:
            pass
    try:
        sent = await send_goodbye(ctx, chat, user, cfg)
        if getattr(sent, "message_id", None):
            await cfg_set(chat.id, last_goodbye=sent.message_id)
    except Exception as e:
        forget_processed(ctx, chat.id, user.id, "bye")
        log.warning("goodbye failed in %s for %s: %s", chat.id, user.id, e)


async def on_join(update, ctx):
    msg, chat = update.message, update.effective_chat
    if not msg or not msg.new_chat_members:
        return
    for user in msg.new_chat_members:
        if user.id == ctx.bot.id:
            await dbase.save_chat(chat.id, chat.title or str(chat.id), chat.username)
            await say(ctx, chat.id, T("<blockquote>Thanks for adding me! ✨ Make me admin so every protection works.</blockquote>"))
            continue
        await process_new_member(ctx, chat, user)


async def on_left(update, ctx):
    msg, chat = update.message, update.effective_chat
    if not msg or not msg.left_chat_member:
        return
    user = msg.left_chat_member
    if msg.from_user and msg.from_user.id != user.id:
        return
    await process_left_member(ctx, chat, user)


async def on_join_request(update, ctx):
    req = update.chat_join_request
    if req:
        log.debug("join request: chat=%s user=%s", req.chat.id, req.from_user.id)


async def on_chat_member(update, ctx):
    mu = update.chat_member
    if not mu:
        return
    chat = mu.chat
    was_member = is_inside_chat(mu.old_chat_member)
    is_now_member = is_inside_chat(mu.new_chat_member)

    if was_member and not is_now_member:
        actor = mu.from_user
        if mu.new_chat_member.status == "left" and actor and actor.id == mu.new_chat_member.user.id:
            await process_left_member(ctx, chat, mu.new_chat_member.user)
        return

    if was_member or not is_now_member:
        return
    await process_new_member(ctx, chat, mu.new_chat_member.user)


async def on_my_chat_member(update, ctx):
    mcu = update.my_chat_member
    if not mcu or mcu.chat.type == ChatType.PRIVATE:
        return
    was_member = is_inside_chat(mcu.old_chat_member)
    is_now_member = is_inside_chat(mcu.new_chat_member)
    if not was_member and is_now_member:
        try:
            await dbase.save_chat(mcu.chat.id, mcu.chat.title or str(mcu.chat.id), mcu.chat.username)
            await say(ctx, mcu.chat.id, T("<blockquote>Thanks for adding me! ✨ Make me admin so every protection works.</blockquote>"))
        except TelegramError:
            pass


def register(app):
    grp = filters.ChatType.GROUPS
    dual_command(app, "setwelcome", setwelcome_cmd, group_only=True, anon_right="change_info")
    app.add_handler(
        MessageHandler(
            filters.CaptionRegex(re.compile(r"^[/.]setwelcome(@\w+)?(\s|$)", re.I)) & grp,
            anon_guard(setwelcome_cmd, right="change_info"),
        )
    )
    dual_command(app, "welcome", welcome_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "resetwelcome", resetwelcome_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "cleanwelcome", cleanwelcome_cmd, group_only=True, anon_right="change_info")

    dual_command(app, "setgoodbye", setgoodbye_cmd, group_only=True, anon_right="change_info")
    app.add_handler(
        MessageHandler(
            filters.CaptionRegex(re.compile(r"^[/.]setgoodbye(@\w+)?(\s|$)", re.I)) & grp,
            anon_guard(setgoodbye_cmd, right="change_info"),
        )
    )
    dual_command(app, "goodbye", goodbye_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "resetgoodbye", resetgoodbye_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "cleangoodbye", cleangoodbye_cmd, group_only=True, anon_right="change_info")

    dual_command(app, "setrules", setrules_cmd, group_only=True, anon_right="change_info")
    dual_command(app, "rules", rules_cmd, group_only=False)
    dual_command(app, "botperms", botperms_cmd, group_only=True, anon_verify=True)

    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, on_join), group=config.WELCOME_GROUP)
    app.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left), group=config.WELCOME_GROUP)
    app.add_handler(ChatJoinRequestHandler(on_join_request), group=config.WELCOME_GROUP)
    app.add_handler(ChatMemberHandler(on_chat_member, ChatMemberHandler.CHAT_MEMBER), group=config.WELCOME_GROUP)
    app.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER), group=config.WELCOME_GROUP)
