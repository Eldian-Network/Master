"""Bot Staff Hierarchy & Role Assignment (Owner -> Hokage -> Jonin -> Chunin -> Genin)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict, List

from telegram import Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, esc, is_bot_owner, mention, resolve_target, say

log = logging.getLogger("roleassign")

ROLE_EMOJI_IDS = [
    "5411508005248187931",
    "5172834782823842584",
    "5256143829672672750",
    "5316553657087435063",
]

OWNER_ID = config.OWNER_ID
SUDOERS_FILE: Path = config.DATA_DIR / "sudoers.json"

HELP_TXT = (
    "<b>🏯 Staff Role Hierarchy</b>\n\n"
    "• <code>/assign</code> (reply or ID) — assign Hokage / Jonin / Chunin / Genin role via Rich Panel\n"
    "• <code>/unassign</code> (reply or ID) — remove staff role below your level\n"
    "• <code>/staffs</code> — view full staff hierarchy (Owner only)"
)

COMMANDS = [
    ("assign", "Assign a bot staff role (Staff)"),
    ("unassign", "Remove a bot staff role (Staff)"),
    ("staffs", "List bot staff hierarchy (Owner)"),
]


def load_roles() -> Dict[str, List[int]]:
    default_roles = {"Hokages": [], "Jonins": [], "Chunins": [], "Genins": []}
    try:
        if not SUDOERS_FILE.exists():
            SUDOERS_FILE.parent.mkdir(parents=True, exist_ok=True)
            SUDOERS_FILE.write_text(json.dumps(default_roles, indent=4), encoding="utf-8")
            return default_roles
        data = json.loads(SUDOERS_FILE.read_text(encoding="utf-8"))
        for k in default_roles:
            data.setdefault(k, [])
        return data
    except Exception as e:
        log.error("Error loading roles: %s", e)
        return default_roles


def save_roles(data: Dict[str, List[int]]) -> None:
    try:
        SUDOERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        SUDOERS_FILE.write_text(json.dumps(data, indent=4), encoding="utf-8")
    except Exception as e:
        log.error("Error saving roles: %s", e)


def ensure_owner_is_hokage() -> None:
    roles = load_roles()
    changed = False
    for oid in config.OWNERS:
        if oid not in roles["Hokages"]:
            roles["Hokages"].append(oid)
            changed = True
    if changed:
        save_roles(roles)


def get_hierarchy_level(user_id: int) -> int:
    """0=Owner, 1=Hokage, 2=Jonin, 3=Chunin, 4=Genin, 999=Regular."""
    if is_bot_owner(user_id):
        return 0
    roles = load_roles()
    if user_id in roles["Hokages"]:
        return 1
    if user_id in roles["Jonins"]:
        return 2
    if user_id in roles["Chunins"]:
        return 3
    if user_id in roles["Genins"]:
        return 4
    return 999


def get_role_name(user_id: int) -> str:
    lvl = get_hierarchy_level(user_id)
    return {0: "Owner", 1: "Hokage", 2: "Jonin", 3: "Chunin", 4: "Genin"}.get(lvl, "Member")


def is_hokage(user_id: int) -> bool:
    return get_hierarchy_level(user_id) <= 1


def is_jonin(user_id: int) -> bool:
    return get_hierarchy_level(user_id) <= 2


def is_chunin(user_id: int) -> bool:
    return get_hierarchy_level(user_id) <= 3


def is_genin(user_id: int) -> bool:
    return get_hierarchy_level(user_id) <= 4


def get_allowed_roles(assigner_id: int) -> List[str]:
    lvl = get_hierarchy_level(assigner_id)
    if lvl == 0:
        return ["Hokage", "Jonin", "Chunin", "Genin"]
    if lvl == 1:
        return ["Jonin", "Chunin", "Genin"]
    if lvl == 2:
        return ["Chunin", "Genin"]
    if lvl == 3:
        return ["Genin"]
    return []


async def _user_display(ctx: ContextTypes.DEFAULT_TYPE, user_id: int) -> str:
    try:
        chat = await ctx.bot.get_chat(user_id)
        name = chat.first_name or str(user_id)
        return f"{mention(user_id, name)} (<code>{user_id}</code>)"
    except Exception:
        return f"{mention(user_id, str(user_id))} (<code>{user_id}</code>)"


# ───────────────────────── COMMANDS ─────────────────────────
async def assign_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, sender = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not sender:
        return
    ensure_owner_is_hokage()

    if get_hierarchy_level(sender.id) > 3:
        await say(ctx, chat.id, T("<blockquote>❌ You don't have permission to use this command.</blockquote>"), reply_to=msg.message_id)
        return

    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>🔍 Please reply to a user or provide a valid User ID / @username.</blockquote>"), reply_to=msg.message_id)
        return

    if get_hierarchy_level(target.id) <= get_hierarchy_level(sender.id):
        await say(ctx, chat.id, T("<blockquote>⛔ You can only assign roles to users below your hierarchy level.</blockquote>"), reply_to=msg.message_id)
        return

    allowed_roles = get_allowed_roles(sender.id)
    if not allowed_roles:
        await say(ctx, chat.id, T("<blockquote>❌ You don't have permission to assign any roles.</blockquote>"), reply_to=msg.message_id)
        return

    rows: list[rp.ButtonRow] = []
    pair: list[rp.PanelButton] = []
    for idx, role in enumerate(allowed_roles):
        icon = ROLE_EMOJI_IDS[idx % len(ROLE_EMOJI_IDS)]
        pair.append(rp.btn(role, f"assign:{role}:{target.id}:{sender.id}", style="primary", icon=icon))
        if len(pair) == 2:
            rows.append(rp.ButtonRow(buttons=pair))
            pair = []
    if pair:
        rows.append(rp.ButtonRow(buttons=pair))
    rows.append(rp.row(rp.btn("Cancel", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)))

    panel = rp.RichPanel(
        blocks=[
            rp.quote("Assign Staff Role", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="🌟"),
            rp.para(f"Assigning role to {mention(target.id, target.first_name)} (<code>{target.id}</code>)\nChoose a role below:"),
            rp.divider(),
            *rows,
        ]
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


async def assign_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    ensure_owner_is_hokage()
    parts = qy.data.split(":")
    if len(parts) != 4:
        await qy.answer()
        return
    role, target_id, sender_id = parts[1], int(parts[2]), int(parts[3])

    if qy.from_user.id != sender_id and not is_bot_owner(qy.from_user.id):
        await qy.answer("🚫 Action not permitted!", show_alert=True)
        return

    if role not in get_allowed_roles(sender_id):
        await qy.answer("❌ Permission denied for this role!", show_alert=True)
        return

    roles = load_roles()
    for existing in ("Hokages", "Jonins", "Chunins", "Genins"):
        if target_id in roles[existing]:
            roles[existing].remove(target_id)

    role_key = f"{role}s"
    roles[role_key].append(target_id)
    save_roles(roles)

    target_info = await _user_display(ctx, target_id)
    await rp.edit_panel(
        qy,
        rp.quick_panel(
            "Role Successfully Assigned",
            f"• User: {target_info}\n• Role: <b>{esc(role)}</b>\n• Assigned by: {mention(qy.from_user)}",
            fallback_emoji="✅",
        ),
    )
    await qy.answer(f"Assigned {role} ✅")


async def unassign_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, sender = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not sender:
        return
    ensure_owner_is_hokage()

    if get_hierarchy_level(sender.id) > 3:
        await say(ctx, chat.id, T("<blockquote>❌ You don't have permission to use this command.</blockquote>"), reply_to=msg.message_id)
        return

    target, _ = await resolve_target(update, ctx)
    if not target:
        await say(ctx, chat.id, T("<blockquote>❌ Invalid user or user ID.</blockquote>"), reply_to=msg.message_id)
        return

    if get_hierarchy_level(target.id) <= get_hierarchy_level(sender.id):
        await say(ctx, chat.id, T("<blockquote>⛔ You can only unassign users below your hierarchy level.</blockquote>"), reply_to=msg.message_id)
        return

    roles = load_roles()
    removed = False
    for role in get_allowed_roles(sender.id) + ["Genin"]:
        rk = f"{role}s"
        if target.id in roles.get(rk, []):
            roles[rk].remove(target.id)
            removed = True

    if removed:
        save_roles(roles)
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Role Removed",
                f"• User: {mention(target.id, target.first_name)} (<code>{target.id}</code>)\n• Removed by: {mention(sender)}",
                fallback_emoji="🗑",
            ),
            reply_to=msg.message_id,
        )
    else:
        await say(ctx, chat.id, T("<blockquote>ℹ️ User had no removable roles.</blockquote>"), reply_to=msg.message_id)


async def staffs_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or not is_bot_owner(user.id):
        return
    ensure_owner_is_hokage()
    roles = load_roles()
    role_display = {
        "Hokages": "🏯 Hokages (Top Level)",
        "Jonins": "🗡️ Jonins (Senior Staff)",
        "Chunins": "⚔️ Chunins (Junior Staff)",
        "Genins": "📘 Genins (Trainees)",
    }
    lines: list[str] = []
    for rk, title in role_display.items():
        members = roles.get(rk, [])
        lines.append(f"<b>{title}</b>")
        if not members:
            lines.append("└ <i>No members</i>\n")
            continue
        for i, uid in enumerate(members, 1):
            prefix = "└" if i == len(members) else "├"
            lines.append(f"{prefix} {await _user_display(ctx, uid)}")
        lines.append("")

    panel = rp.RichPanel(
        blocks=[
            rp.quote("Staff Hierarchy", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="🔷"),
            rp.para("\n".join(lines).strip()),
            rp.divider(),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id)


def register(app):
    ensure_owner_is_hokage()
    dual_command(app, "assign", assign_cmd, group_only=False)
    dual_command(app, "unassign", unassign_cmd, group_only=False)
    dual_command(app, "staffs", staffs_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(assign_cb, pattern=r"^assign:"))
