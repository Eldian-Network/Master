"""Alive status command (/alive & .alive) with Rich Panel, ping, uptime & version alert."""
from __future__ import annotations

import os
import platform
import resource
import sys
import time
from datetime import datetime, timedelta, timezone

import pymongo
import telegram
from telegram import Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, esc, mention

try:
    import psutil
except ImportError:
    psutil = None

IST = timezone(timedelta(hours=5, minutes=30), "IST")
_START_TS = time.time()
_START_STR = datetime.now(IST).strftime("%Y-%m-%d %I:%M %p IST")

COMMANDS = [
    ("alive", "Check bot status, ping, uptime & system info"),
]


def _sys_usage() -> tuple[str, str]:
    if psutil is not None:
        cpu = f"{psutil.cpu_percent(interval=None):.1f}%"
        mem = f"{psutil.virtual_memory().percent:.1f}%"
        return cpu, mem
    try:
        load = os.getloadavg()[0]
        cpu = f"{load:.2f} load"
    except Exception:
        cpu = "N/A"
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    mb = rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024.0
    return cpu, f"{mb:.1f} MB RSS"


async def alive_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return

    t0 = time.perf_counter()
    probe = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Pinging...", "Checking bot responsiveness...", fallback_emoji="⚡"),
        reply_to=msg.message_id,
    )
    ping_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    uptime_sec = int(time.time() - _START_TS)
    h, rem = divmod(uptime_sec, 3600)
    m, s = divmod(rem, 60)
    uptime_str = f"{h}h {m}m {s}s"
    cpu_s, mem_s = _sys_usage()

    me = ctx.application.bot_data.get("me")
    bot_m = mention(me.id, config.BOT_NAME or me.first_name) if me else esc(config.BOT_NAME)

    body = (
        f"『 {bot_m} Is Alive Baby 🐾🐾 』\n\n"
        f"• Uptime: <code>{uptime_str}</code>\n"
        f"• Version: <code>{esc(config.BOT_VERSION)}</code>\n\n"
        f"⚙️ <b>System Status:</b>\n"
        f"• CPU Usage: <code>{cpu_s}</code>\n"
        f"• Memory Usage: <code>{mem_s}</code>\n"
        f"• Ping: <code>{ping_ms} ms</code>\n"
        f"• Started At: <code>{_START_STR}</code>\n\n"
        f"📌 Use <code>/help</code> to explore all modules and defender protections!"
    )

    panel = rp.RichPanel(
        blocks=[
            rp.quote(f"{config.BOT_NAME} — Online", emoji_id=config.ON_ICON, fallback="🐾"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn("Support", url=config.SUPPORT_URL, style="primary", icon=config.MAIN_SUPPORT_EMOJI_ID),
                rp.btn("Info", "alive:version", style="primary", icon=config.MAIN_COMMANDS_EMOJI_ID),
            ),
            rp.row(
                rp.btn("Owner", url=config.OWNER_URL, style="primary", icon=config.MAIN_OWNER_EMOJI_ID),
                rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
        ]
    )
    html_text, markup = panel.to_html_and_markup()
    try:
        await probe.edit_text(html_text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except Exception:
        await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def alive_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy:
        return
    if qy.data == "alive:version":
        info = (
            f"⚡ Bot Version: {config.BOT_VERSION}\n"
            f"📦 PTB Version: {telegram.__version__}\n"
            f"🍃 PyMongo Version: {pymongo.__version__}\n"
            f"🐍 Python Version: {platform.python_version()}"
        )
        await qy.answer(info, show_alert=True)
        return
    await qy.answer()


def register(app):
    dual_command(app, "alive", alive_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(alive_cb, pattern=r"^alive:"))
