"""Interactive Rich Panel router for /start, /help, /settings, source_code, profile, and admin groups."""
from __future__ import annotations

import asyncio
import html
import logging
import time
from contextlib import suppress

from telegram import ReactionTypeEmoji, Update
from telegram.constants import ChatMemberStatus, ChatType, ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, esc, is_bot_owner, is_dev, is_full_admin, mention, strip_custom_emojis
from modules import (
    admin,
    announcements,
    antiflood,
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
    purge,
    quotly,
    request as request_mod,
    roleassign,
    startlogs,
    stickers,
    tagall,
    uploader,
    userinfo,
    welcome,
    wordfilter,
    wordseek,
)

log = logging.getLogger("panels")

_STARTED_AT = time.time()

START_REACTION_EMOJI = "🍓"
START_GREET_EMOJI_ID = "5219672809936006424"
START_SEQUENCE_EMOJIS: tuple[tuple[str, str], ...] = (
    ("6170217276621465566", "✨"),
    ("5260567255145539253", "💫"),
    ("5411439857002113489", "🌸"),
)
START_EMOJI_DELAY: float = 0.5

# Complete Help Directory using MODULE_EMOJI + HELP_EMOJI_IDS
HELP_SECTIONS: list[tuple[str, str, str, str]] = [
    ("guardian", "Guardian", config.MODULE_EMOJI["guardian"], guardian.HELP_TXT),
    ("nsfw", "NSFW Guard", config.HELP_EMOJI_IDS[1], nsfw.HELP_TXT),
    ("wordfilter", "Word Filter", config.MODULE_EMOJI["blocklist"], wordfilter.HELP_TXT),
    ("locks", "Locks (34)", config.MODULE_EMOJI["locks"], locks.HELP_TXT),
    ("antiflood", "Antiflood", config.MODULE_EMOJI["moderation"], antiflood.HELP_TXT),
    ("admin", "Admin & Mod", config.MODULE_EMOJI["admin"], defender.MOD_HELP_TXT),
    ("filters", "Filters", config.MODULE_EMOJI["filter"], filters_mod.HELP_TXT),
    ("welcome", "Greetings", config.MODULE_EMOJI["greeting"], welcome.HELP_TXT),
    ("request", "Join Request", config.MODULE_EMOJI["request"], request_mod.HELP_TXT),
    ("announcements", "Announcements", config.MODULE_EMOJI["log channel"], announcements.HELP_TXT),
    ("nightmode", "Night Mode", config.MODULE_EMOJI["nightmode"], nightmode.HELP_TXT),
    ("purge", "Purge & Clean", config.MODULE_EMOJI["purge"], purge.HELP_TXT + "\n\n" + cleancommand.HELP_TXT),
    ("logchannel", "Log Channel", config.MODULE_EMOJI["log channel"], logchannel.HELP_TXT),
    ("couple", "Couple & Waifu", config.MODULE_EMOJI["couple"], couple.HELP_TXT),
    ("fun", "Fun & Reactions", config.MODULE_EMOJI["fun"], fun.HELP_TXT),
    ("wordseek", "WordSeek", config.MODULE_EMOJI["wordseek"], wordseek.HELP_TXT),
    ("music", "Music Player", config.MODULE_EMOJI["music"], music.HELP_TXT),
    ("stickers", "Stickers & MMF", config.MODULE_EMOJI["stickers"], stickers.HELP_TXT),
    ("quotly", "Quotly", config.MODULE_EMOJI["quotly"], quotly.HELP_TXT),
    ("instagram", "Instagram DL", config.MODULE_EMOJI["instagram"], instagram.HELP_TXT),
    ("uploader", "Uploader", config.MODULE_EMOJI["quotly"], uploader.HELP_TXT),
    ("tagall", "Tag All", config.NAV_NEXT_EMOJI_ID, tagall.HELP_TXT),
    ("userinfo", "ID & Info", config.MODULE_EMOJI["userinfo"], userinfo.HELP_TXT),
    ("fonts", "Fonts (39)", config.MODULE_EMOJI["wordseek"], fonts.HELP_TXT),
    ("staff", "Staff Roles", config.MAIN_OWNER_EMOJI_ID, roleassign.HELP_TXT),
    ("global", "Global Actions", config.MODULE_EMOJI["global"], global_actions.HELP_TXT),
]


def _uptime_str() -> str:
    sec = int(time.time() - _STARTED_AT)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m, sec = divmod(sec, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    parts.append(f"{sec}s")
    return " ".join(parts)


async def home_panel(ctx: ContextTypes.DEFAULT_TYPE, user) -> rp.RichPanel:
    me = ctx.application.bot_data.get("me")
    username = me.username if me else "Bot"
    bot_name = config.BOT_NAME or (me.first_name if me else "Nobara Kugisaki")
    bot_m = mention(me.id, bot_name) if me else f"<b>{esc(bot_name)}</b>"
    user_m = mention(user)
    try:
        stats = await dbase.db_stats()
    except Exception:
        stats = {"users": 0, "active_users": 0, "groups": 0, "active_groups": 0, "gmuted": 0, "gbanned": 0}
    add_url = (
        f"https://t.me/{username}?startgroup=true"
        "&admin=delete_messages+restrict_members+ban_users+pin_messages+invite_users+change_info+promote_members"
    )
    img_anchor = f'<a href="{esc(config.START_IMG_URL)}">✨</a> ' if config.START_IMG_URL else "✨ "
    owner_btn = (
        rp.btn("Owner", url=config.OWNER_URL, style="primary", icon=config.MAIN_OWNER_EMOJI_ID)
        if config.OWNER_URL.startswith(("https://", "http://"))
        else rp.btn("Owner", "ui:owner", style="primary", icon=config.MAIN_OWNER_EMOJI_ID)
    )

    intro = (
        f"<b>Hey, {user_m} 🧸</b>\n"
        f"<b>I am {bot_m} ♡, your versatile management bot, designed to help you take control "
        f"of your groups with ease using my powerful modules and commands!</b>"
    )
    what_i_do = (
        f"{img_anchor}<b>What I Can Do:</b>\n"
        f" • Seamless management of your groups\n"
        f" • Powerful moderation &amp; defender tools\n"
        f" • Fun and engaging features\n\n"
        f"📚 <b>Need Help?</b>\n"
        f"Click the Help button below to get all the details about my modules and commands."
    )
    return rp.RichPanel(
        blocks=[
            rp.quote(intro, emoji_id=config.MAIN_ADD_EMOJI_ID, fallback="🧸"),
            rp.para(what_i_do),
            rp.expandable_quote(
                f"⚡ Live Metrics\n"
                f"• Total Users: {stats.get('users', stats.get('active_users', 0)):,}\n"
                f"• Total Groups: {stats.get('groups', stats.get('active_groups', 0)):,}\n"
                f"• Unauthorized Dictionary: {wordfilter.WORD_DB.total_count:,} terms\n"
                f"• Global Mutes: {stats.get('gmuted', 0)} • Global Bans: {stats.get('gbanned', 0)}\n"
                f"• Uptime: {_uptime_str()}"
            ),
            rp.divider(),
            rp.row(rp.btn("Add Bot to Group", url=add_url, style="success", icon=config.MAIN_ADD_EMOJI_ID)),
            rp.row(
                rp.btn("Help & Commands", "ui:help_index", style="primary", icon=config.MAIN_COMMANDS_EMOJI_ID),
                rp.btn("My Groups", "ui:groups", style="primary", icon=config.HELP_EMOJI_IDS[0]),
            ),
            rp.row(
                rp.btn("Support", url=config.SUPPORT_URL, style="primary", icon=config.MAIN_SUPPORT_EMOJI_ID),
                owner_btn,
            ),
            rp.row(
                rp.btn("My Profile", "ui:profile", style="primary", icon=config.HELP_EMOJI_IDS[2]),
                rp.btn("Source Code", "source_code", style="primary", icon=config.MAIN_SOURCE_EMOJI_ID),
            ),
            rp.divider(),
            rp.footer(),
        ]
    )


def owner_panel() -> rp.RichPanel:
    body = (
        f"👑 <b>Bot Owner:</b> {mention(config.BOT_OWNER_ID, 'Owner')}\n"
        f"👨‍💻 <b>Developer:</b> <a href=\"tg://user?id=7392339658\">𝐒ᴜɴɢ ⌯ 𝐉ɪɴᴡᴏᴏ</a>\n"
        f"💬 <b>Support Chat:</b> {esc(config.SUPPORT_CHAT)}"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Bot Owner & Support", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="👑"),
            rp.para(body),
            rp.divider(),
            rp.row(rp.btn("Support Group", url=config.SUPPORT_URL, style="success", icon=config.MAIN_SUPPORT_EMOJI_ID)),
            *rp.nav_blocks(back_cb="ui:home", close_cb="ui:close"),
            rp.footer(),
        ]
    )


def source_code_panel() -> rp.RichPanel:
    body = (
        '✨ <b>Name:</b> Nobara Kugisaki\n'
        '👨‍💻 <b>Developer:</b> <a href="tg://user?id=7392339658">𝐒ᴜɴɢ ⌯ 𝐉ɪɴᴡᴏᴏ</a>\n\n'
        '🤖 <b>Bots Under This Repository:</b>\n'
        '   • <a href="https://t.me/MakiZeninXrobot">Maki Zenin</a>\n'
        '   • <a href="https://t.me/Mikasa_Xprobot">Mikasa Ackerman</a>\n\n'
        '📂 <b>Source Code:</b> <a href="https://github.com/Eldian-Network/Nobara">Nobara GitHub Repository</a>'
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Source Code & Repository", emoji_id=config.MAIN_SOURCE_EMOJI_ID, fallback="📂"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn("GitHub Repo", url="https://github.com/Eldian-Network/Nobara", style="success", icon=config.MAIN_SOURCE_EMOJI_ID),
            ),
            *rp.nav_blocks(back_cb="ui:home", close_cb="ui:close"),
            rp.footer(),
        ]
    )


def help_index_panel(page: int = 0) -> rp.RichPanel:
    per_page = 10
    total_pages = max(1, (len(HELP_SECTIONS) + per_page - 1) // per_page)
    page = page % total_pages
    start = page * per_page
    chunk = HELP_SECTIONS[start : start + per_page]

    rows: list[rp.ButtonRow] = []
    pair: list[rp.PanelButton] = []
    for offset, (_key, title, emoji_id, _txt) in enumerate(chunk):
        idx = start + offset
        pair.append(rp.btn(title, f"ui:help:{idx}", style="primary", icon=emoji_id))
        if len(pair) == 2:
            rows.append(rp.ButtonRow(buttons=pair))
            pair = []
    if pair:
        rows.append(rp.ButtonRow(buttons=pair))

    prev_cb = f"ui:hpage:{(page - 1) % total_pages}" if total_pages > 1 else None
    next_cb = f"ui:hpage:{(page + 1) % total_pages}" if total_pages > 1 else None

    return rp.RichPanel(
        blocks=[
            rp.quote(f"Command Directory ({page + 1}/{total_pages})", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📰"),
            rp.para(
                "All commands work with both <code>/</code> and <code>.</code> prefixes.\n"
                "Select a module below:"
            ),
            rp.divider(),
            *rows,
            *rp.nav_blocks(back_cb="ui:home", close_cb="ui:close", prev_cb=prev_cb, next_cb=next_cb),
            rp.footer(),
        ]
    )


def help_module_panel(idx: int) -> rp.RichPanel:
    total = len(HELP_SECTIONS)
    idx = idx % total
    _key, title, emoji_id, body = HELP_SECTIONS[idx]
    prev_idx = (idx - 1) % total
    next_idx = (idx + 1) % total
    return rp.RichPanel(
        blocks=[
            rp.quote(f"{title} ({idx + 1}/{total})", emoji_id=emoji_id, fallback="🛡"),
            rp.para(body),
            *rp.nav_blocks(
                back_cb="ui:help_index",
                close_cb="ui:close",
                prev_cb=f"ui:help:{prev_idx}",
                next_cb=f"ui:help:{next_idx}",
            ),
            rp.footer(),
        ]
    )


async def profile_panel(user) -> rp.RichPanel:
    role = roleassign.get_role_name(user.id)
    last = "—"
    try:
        doc = await dbase.get_user(user.id)
        if doc and doc.get("last_seen"):
            last = time.strftime("%Y-%m-%d %H:%M", time.localtime(doc["last_seen"]))
    except Exception:
        pass
    return rp.RichPanel(
        blocks=[
            rp.quote("My Profile", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="👤"),
            rp.para(
                f"• Name: {html.escape(user.first_name or 'User')}\n"
                f"• Username: {'@' + user.username if user.username else '—'}\n"
                f"• ID: <code>{user.id}</code>\n"
                f"• Role: <b>{role}</b>\n"
                f"• Last active: <code>{last}</code>"
            ),
            *rp.nav_blocks(back_cb="ui:home", close_cb="ui:close"),
            rp.footer(),
        ]
    )


async def groups_panel(ctx: ContextTypes.DEFAULT_TYPE, user) -> rp.RichPanel:
    me = ctx.application.bot_data.get("me")
    username = me.username if me else "Bot"
    is_priv = is_bot_owner(user.id) or is_dev(user.id)
    groups = await dbase.get_all_groups()
    sem = asyncio.Semaphore(5)

    async def check(g):
        if is_priv:
            return g
        async with sem:
            try:
                m = await ctx.bot.get_chat_member(g["chat_id"], user.id)
                if m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
                    return g
            except TelegramError:
                pass
        return None

    mine = [g for g in await asyncio.gather(*[check(g) for g in groups[:60]]) if g]
    if not mine:
        body = "No managed groups found.\nAdd the bot to a group where you are an admin, then run <code>.settings</code> there."
    else:
        lines = [f"• {html.escape(str(g.get('chat_title') or g['chat_id']))} — <code>{g['chat_id']}</code>" for g in mine[:15]]
        body = "\n".join(lines) + (f"\n…and {len(mine) - 15} more" if len(mine) > 15 else "")

    add_url = (
        f"https://t.me/{username}?startgroup=true"
        "&admin=delete_messages+restrict_members+ban_users+pin_messages+invite_users+change_info+promote_members"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("My Admin Groups", emoji_id=config.HELP_EMOJI_IDS[0], fallback="👑"),
            rp.para(body),
            rp.divider(),
            rp.row(rp.btn("Add Bot to Group", url=add_url, style="success", icon=config.MAIN_ADD_EMOJI_ID)),
            *rp.nav_blocks(back_cb="ui:home", close_cb="ui:close"),
            rp.footer(),
        ]
    )


async def group_settings_panel(chat_id: int, chat_title: str) -> rp.RichPanel:
    g_cfg = await dbase.guardian_get(chat_id) or {}
    c_cfg = await dbase.cfg_get(chat_id) or {}
    l_cfg = await dbase.locks_get(chat_id)
    af_cfg = await dbase.antiflood_get(chat_id) or {}
    g_on = bool(g_cfg.get("enabled"))
    nsfw_on = bool(c_cfg.get("nsfw_on"))
    wf_on = bool(c_cfg.get("wf_on", False))
    af_on = bool(af_cfg.get("limit") or af_cfg.get("timer_count"))
    raid_on = bool(c_cfg.get("raid_mode"))
    ann_on = await dbase.is_announcements_enabled(chat_id)
    locks_cnt = len(l_cfg.get("locks") or set())

    body = (
        f"Chat: <b>{html.escape(chat_title or str(chat_id))}</b>\n\n"
        f"• Guardian (Edit/Media): <b>{'🟢 ON' if g_on else '🔴 OFF'}</b>\n"
        f"• NSFW AI Guard: <b>{'🟢 ON' if nsfw_on else '🔴 OFF'}</b>\n"
        f"• Unauthorized Text Filter: <b>{'🟢 ON' if wf_on else '🔴 OFF'}</b>\n"
        f"• Active Locks: <b>{locks_cnt}</b> • Antiflood: <b>{'🟢' if af_on else '🔴'}</b> • Raid: <b>{'🛡' if raid_on else '🔴'}</b>\n"
        f"• Announcements: <b>{'🟢 ON' if ann_on else '🔴 OFF'}</b>"
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Group Defender Dashboard", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="🛡"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn("Guardian", f"ui:open:guard:{chat_id}", style="primary", icon=config.MODULE_EMOJI["guardian"]),
                rp.btn("NSFW Guard", f"ui:open:nsfw:{chat_id}", style="primary", icon=config.HELP_EMOJI_IDS[1]),
            ),
            rp.row(
                rp.btn("Word Filter", f"ui:open:wf:{chat_id}", style="primary", icon=config.MODULE_EMOJI["blocklist"]),
                rp.btn("Lock Types", f"ui:open:locks:{chat_id}", style="primary", icon=config.MODULE_EMOJI["locks"]),
            ),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
            rp.footer(),
        ]
    )


def build_group_start_text(first_name: str) -> str:
    return (
        f'<tg-emoji emoji-id="5172834782823842584">✨</tg-emoji> '
        f"<b>Hello, {esc(first_name or 'User')} &lt;3</b>\n"
        f'<tg-emoji emoji-id="5447410659077661506">🌐</tg-emoji> '
        f"Click the button below to explore my features!"
    )


def group_start_panel(ctx: ContextTypes.DEFAULT_TYPE, user, *, start_param: str = "help") -> rp.RichPanel:
    me = ctx.application.bot_data.get("me")
    username = me.username if me else "Nobara_Xprobot"
    fname = getattr(user, "first_name", None) or "User"
    return rp.RichPanel(
        blocks=[
            rp.quote(build_group_start_text(fname)),
            rp.divider(),
            rp.row(
                rp.btn(
                    "Start in PM",
                    url=f"https://t.me/{username}?start={start_param}",
                    style="primary",
                    icon=config.PREMIUM_EMOJIS["💎"],
                )
            ),
            rp.footer(),
        ]
    )


async def _send_html_safe(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, html_text: str):
    """Send HTML text with <tg-emoji>, gracefully stripping custom emoji tags if unsupported."""
    try:
        return await ctx.bot.send_message(chat_id, html_text, parse_mode=ParseMode.HTML)
    except BadRequest as e:
        if "emoji" in str(e).lower():
            with suppress(TelegramError):
                return await ctx.bot.send_message(chat_id, strip_custom_emojis(html_text), parse_mode=ParseMode.HTML)
        return None
    except TelegramError:
        return None


async def _edit_html_safe(bot, chat_id: int, message_id: int, html_text: str) -> bool:
    """Edit an HTML message with <tg-emoji>, gracefully stripping custom emoji tags if unsupported."""
    try:
        await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=html_text, parse_mode=ParseMode.HTML)
        return True
    except BadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err:
            return True
        if "emoji" in err:
            with suppress(TelegramError):
                await bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=strip_custom_emojis(html_text),
                    parse_mode=ParseMode.HTML,
                )
                return True
        return False
    except TelegramError:
        return False


async def _play_start_intro(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user) -> None:
    """Greeting + 3 sequential premium emojis edited in-place (0.5s each) before /start panel."""
    fname = esc(getattr(user, "first_name", None) or "User")
    greet_html = T(f'<b>Hieee {fname}...</b> <tg-emoji emoji-id="{START_GREET_EMOJI_ID}">✨</tg-emoji>')
    greet_msg = await _send_html_safe(ctx, chat_id, greet_html)
    if greet_msg is not None:
        await asyncio.sleep(START_EMOJI_DELAY)
        with suppress(TelegramError):
            await greet_msg.delete()

    first_id, first_fb = START_SEQUENCE_EMOJIS[0]
    em_msg = await _send_html_safe(ctx, chat_id, f'<tg-emoji emoji-id="{first_id}">{first_fb}</tg-emoji>')
    if em_msg is not None:
        await asyncio.sleep(START_EMOJI_DELAY)
        for emoji_id, fallback in START_SEQUENCE_EMOJIS[1:]:
            await _edit_html_safe(
                ctx.bot,
                chat_id,
                em_msg.message_id,
                f'<tg-emoji emoji-id="{emoji_id}">{fallback}</tg-emoji>',
            )
            await asyncio.sleep(START_EMOJI_DELAY)
        with suppress(TelegramError):
            await em_msg.delete()


async def start_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    try:
        await dbase.add_user(user.id, user.first_name, user.username)
    except Exception:
        pass

    # React to the /start message with 🍓 (big=True)
    with suppress(TelegramError):
        await ctx.bot.set_message_reaction(
            chat_id=chat.id,
            message_id=msg.message_id,
            reaction=[ReactionTypeEmoji(START_REACTION_EMOJI)],
            is_big=True,
        )

    if chat.type == ChatType.PRIVATE:
        await startlogs.log_user_start(ctx, user)
        deep = (ctx.args[0].lower() if ctx.args else "").strip()
        if deep == "help":
            await rp.send_panel(ctx, chat.id, help_index_panel(0), reply_to=msg.message_id)
            return
        if deep.startswith("help_"):
            mod_q = deep[5:]
            for idx, (key, _title, _em, _txt) in enumerate(HELP_SECTIONS):
                if mod_q == key or mod_q in key:
                    await rp.send_panel(ctx, chat.id, help_module_panel(idx), reply_to=msg.message_id)
                    return
            await rp.send_panel(ctx, chat.id, help_index_panel(0), reply_to=msg.message_id)
            return

        await _play_start_intro(ctx, chat.id, user)
        await rp.send_panel(
            ctx,
            chat.id,
            await home_panel(ctx, user),
            reply_to=msg.message_id,
            disable_web_page_preview=not bool(config.START_IMG_URL),
        )
    else:
        await rp.send_panel(ctx, chat.id, group_start_panel(ctx, user, start_param="help"), reply_to=msg.message_id)


async def help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat:
        return
    if chat.type != ChatType.PRIVATE:
        param = f"help_{ctx.args[0].lower()}" if ctx.args else "help"
        await rp.send_panel(ctx, chat.id, group_start_panel(ctx, user, start_param=param), reply_to=msg.message_id)
        return
    if ctx.args:
        q_arg = ctx.args[0].lower()
        for idx, (key, _title, _em, _txt) in enumerate(HELP_SECTIONS):
            if q_arg == key or q_arg in key:
                await rp.send_panel(ctx, chat.id, help_module_panel(idx), reply_to=msg.message_id)
                return
    await rp.send_panel(ctx, chat.id, help_index_panel(0), reply_to=msg.message_id)


async def settings_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await rp.send_panel(
            ctx,
            chat.id,
            await home_panel(ctx, user),
            reply_to=msg.message_id,
            disable_web_page_preview=not bool(config.START_IMG_URL),
        )
        return
    if not await is_full_admin(ctx, chat.id, user.id):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Admin Only", "Only admins can open Group Defender settings.", fallback_emoji="⚠️"),
            reply_to=msg.message_id,
        )
        return
    await rp.send_panel(ctx, chat.id, await group_settings_panel(chat.id, chat.title or str(chat.id)), reply_to=msg.message_id)


async def ui_router_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    data = qy.data
    user = qy.from_user

    if data == "ui:close":
        await qy.answer()
        try:
            await qy.message.delete()
        except TelegramError:
            pass
        return

    if data == "source_code":
        await qy.answer()
        await rp.edit_panel(qy, source_code_panel())
        return

    if data == "ui:owner":
        await qy.answer()
        await rp.edit_panel(qy, owner_panel())
        return

    if data == "ui:home":
        await rp.edit_panel(qy, await home_panel(ctx, user), disable_web_page_preview=not bool(config.START_IMG_URL))
        await qy.answer()
        return

    if data == "ui:help_index":
        await rp.edit_panel(qy, help_index_panel(0))
        await qy.answer()
        return

    if data.startswith("ui:hpage:"):
        page = int(data.split(":")[2])
        await rp.edit_panel(qy, help_index_panel(page))
        await qy.answer()
        return

    if data.startswith("ui:help:"):
        idx = int(data.split(":")[2])
        await rp.edit_panel(qy, help_module_panel(idx))
        await qy.answer()
        return

    if data == "ui:profile":
        await rp.edit_panel(qy, await profile_panel(user))
        await qy.answer()
        return

    if data == "ui:groups":
        await rp.edit_panel(qy, await groups_panel(ctx, user))
        await qy.answer()
        return

    if data.startswith("ui:open:"):
        parts = data.split(":")
        if len(parts) == 4:
            section, chat_id = parts[2], int(parts[3])
            if not await is_full_admin(ctx, chat_id, user.id):
                await qy.answer("Only admins can access group settings.", show_alert=True)
                return
            if section == "guard":
                cfg = await dbase.guardian_get(chat_id) or {}
                await rp.edit_panel(qy, guardian._guard_status_panel(chat_id, cfg))
            elif section == "nsfw":
                cfg = await dbase.cfg_get(chat_id) or {}
                await rp.edit_panel(qy, nsfw._nsfw_status_panel(chat_id, cfg))
            elif section == "wf":
                cfg = await dbase.cfg_get(chat_id) or {}
                await rp.edit_panel(qy, wordfilter._status_panel(chat_id, cfg))
            elif section == "locks":
                await rp.edit_panel(qy, locks.build_locktypes_panel(show_back=True))
            await qy.answer()
            return

    await qy.answer()


def register(app):
    dual_command(app, "start", start_cmd, group=config.PANEL_GROUP)
    dual_command(app, "help", help_cmd, group=config.PANEL_GROUP)
    dual_command(app, "settings", settings_cmd, group=config.PANEL_GROUP, anon_right="delete_messages")
    app.add_handler(CallbackQueryHandler(ui_router_cb, pattern=r"^(?:ui:|source_code$)"), group=config.PANEL_GROUP)
