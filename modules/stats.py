"""Live Bot & Group Defender Statistics Rich Panel (/stats and .stats)."""
from __future__ import annotations

import logging
import platform
import resource
import shutil
import sys
import time

import telegram
from telegram import Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import database as dbase
import rich_panel as rp
from common import T, dual_command, is_bot_owner, is_dev, is_group_admin
from modules import nsfw, wordfilter
from resilience import get_resilience_stats

log = logging.getLogger("stats")

_BOOT_TIME = time.time()

HELP_TXT = (
    "<b>📊 Live Bot &amp; Defender Statistics</b>\n"
    "• <code>.stats</code> / <code>/stats</code> — show live users, groups, defense counters, "
    "MongoDB latency, and system runtime metrics in an interactive Rich Panel."
)

COMMANDS = [
    ("stats", "Show live bot & defender statistics"),
]


def _uptime_str() -> str:
    sec = int(time.time() - _BOOT_TIME)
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


def _memory_mb() -> float:
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports ru_maxrss in bytes, Linux reports kilobytes
    if sys.platform == "darwin":
        return round(rss / (1024 * 1024), 1)
    return round(rss / 1024.0, 1)


async def build_stats_panel(ctx: ContextTypes.DEFAULT_TYPE) -> rp.RichPanel:
    s = await dbase.detailed_stats()
    me = ctx.application.bot_data.get("me")
    bot_label = config.BOT_NAME or (me.first_name if me else "Guardian Defender")
    bcast_active = bool(ctx.application.bot_data.get("broadcast_running"))

    nsfw_s = nsfw._stats
    res = get_resilience_stats()
    overview = (
        f"• Active Users: <b>{s['active_users']:,}</b> (total {s['total_users']:,} • inactive {s['dead_users']:,})\n"
        f"• Active Groups: <b>{s['active_groups']:,}</b> (total {s['total_groups']:,} • inactive {s['dead_groups']:,})\n"
        f"• Global Actions: <b>{s['gmuted']}</b> gmuted • <b>{s['gbanned']}</b> gbanned\n"
        f"• MongoDB Ping: <code>{s['ping_ms']} ms</code> • Uptime: <code>{_uptime_str()}</code>"
    )

    defense_details = (
        f"🛡 Defense Modules\n"
        f"• Guardian Enabled: {s['guardian_on']} (pending deletes: {s['pending_deletions']})\n"
        f"• WordFilter Active: {s['wf_active']} ({wordfilter.WORD_DB.total_count:,} terms)\n"
        f"• NSFW Guard: {s['nsfw_on']} groups (scanned {nsfw_s['scanned']} • removed {nsfw_s['removed']} • alerts {nsfw_s['gray']})\n"
        f"• Antiflood: {s['antiflood_on']} • Night Mode: {s['nightmode_on']} • Raid: {s['raid_on']}\n"
        f"• Log Channels: {s['logchannel_on']} • Saved Filters: {s['filters_count']} • Warned: {s['warned_users']}\n\n"
        f"⚡ Flood Guard &amp; Resilience\n"
        f"• API Requests: {res['requests']:,} (inflight: {res['inflight']})\n"
        f"• Throttled: {res['throttled']:,} • 429 FloodWaits: {res['flood_waits']:,} • Retries: {res['retries']:,}\n"
        f"• Load-Shed: {res['shed']:,} • Cmd Throttled: {res['cmd_throttled']:,} • Cooldowns: {res['active_cooldowns']}\n"
        f"• Handled Errors: {res['errors_total']:,}\n\n"
        f"⚙️ Runtime\n"
        f"• Python: {platform.python_version()} • PTB: {telegram.__version__} • RAM: {_memory_mb()} MB\n"
        f"• NudeNet: {'ready' if nsfw.model_ready() else 'not installed'} • Classifier: {nsfw.clf_state()}\n"
        f"• FFmpeg: {'yes' if shutil.which('ffmpeg') else 'no'} • Broadcast: {'running' if bcast_active else 'idle'}"
    )

    return rp.RichPanel(
        blocks=[
            rp.quote(f"{bot_label} — Live Stats", emoji_id=config.MAIN_COMMANDS_EMOJI_ID, fallback="📊"),
            rp.para(overview),
            rp.expandable_quote(defense_details),
            rp.divider(),
            rp.row(
                rp.btn("Refresh", "stats:refresh", style="primary", icon=config.NAV_NEXT_EMOJI_ID),
                rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
            rp.footer(),
        ]
    )


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    # Allow bot owners/devs everywhere, and group admins inside groups
    allowed = is_bot_owner(user.id) or is_dev(user.id)
    if not allowed and chat.type != "private":
        allowed = await is_group_admin(ctx, chat.id, user.id)
    if not allowed:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Restricted", "Only bot owners or group admins can view live stats.", fallback_emoji="⚠️"),
            reply_to=msg.message_id,
        )
        return

    panel = await build_stats_panel(ctx)
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def stats_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    if qy.data == "stats:refresh":
        panel = await build_stats_panel(ctx)
        await rp.edit_panel(qy, panel)
        await qy.answer("Stats refreshed ✅")
        return
    await qy.answer()


def register(app):
    dual_command(app, "stats", stats_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(stats_cb, pattern=r"^stats:"))
