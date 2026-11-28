"""Universal Anonymous Admin Rich Panel Verification.

Detects anonymous admins via `msg.sender_chat.id == chat.id` (no hardcoded
ANON_ADMIN_ID needed). When an anonymous admin invokes any admin/owner command,
this module sends a coloured Rich Panel verification card; once the real admin
taps Verify, Telegram supplies their real `from_user`, we verify their exact
admin/owner rights, and automatically execute the deferred command as that
verified real user.
"""
from __future__ import annotations

import logging
import secrets
from typing import Any, Callable

from telegram import Update
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
import rich_panel as rp
from cache import TTLCache
from common import esc, is_bot_owner, mention

log = logging.getLogger("anonverify")

_PENDING = TTLCache(maxsize=2000, ttl=180.0)

_RIGHT_LABELS: dict[str, str] = {
    "can_delete_messages": "Delete Messages",
    "delete_messages": "Delete Messages",
    "can_restrict_members": "Ban / Restrict Users",
    "restrict_members": "Ban / Restrict Users",
    "can_change_info": "Change Group Info",
    "change_info": "Change Group Info",
    "can_promote_members": "Add New Admins",
    "promote_members": "Add New Admins",
    "can_pin_messages": "Pin Messages",
    "pin_messages": "Pin Messages",
    "can_invite_users": "Invite Users",
    "invite_users": "Invite Users",
}


def _norm_right_attr(right: str | None) -> str | None:
    if not right:
        return None
    r = right.strip().lower()
    return r if r.startswith("can_") else f"can_{r}"


class VerifiedMessageProxy:
    """Lightweight proxy over telegram.Message replacing from_user and clearing sender_chat."""

    def __init__(self, orig_msg, verified_user):
        self._orig = orig_msg
        self._user = verified_user

    @property
    def from_user(self):
        return self._user

    @property
    def sender_chat(self):
        return None

    def __getattr__(self, item: str) -> Any:
        return getattr(self._orig, item)


class VerifiedUpdateProxy:
    """Lightweight proxy over telegram.Update presenting the real verified admin."""

    def __init__(self, orig_update: Update, verified_user):
        self._orig = orig_update
        self._user = verified_user
        orig_msg = orig_update.effective_message
        self._msg = VerifiedMessageProxy(orig_msg, verified_user) if orig_msg else None

    @property
    def effective_user(self):
        return self._user

    @property
    def effective_message(self):
        return self._msg

    @property
    def message(self):
        return self._msg

    @property
    def effective_chat(self):
        return self._orig.effective_chat

    def __getattr__(self, item: str) -> Any:
        return getattr(self._orig, item)


def build_verify_panel(token: str, command_label: str, *, required_right: str | None = None, owner_only: bool = False) -> rp.RichPanel:
    if owner_only:
        req_text = "Group Owner"
    elif required_right:
        req_text = _RIGHT_LABELS.get(required_right, required_right.replace("can_", "").replace("_", " ").title())
    else:
        req_text = "Group Admin"

    cmd_txt = f"<code>{esc(command_label)}</code>" if command_label else "this command"
    body = (
        f"You are acting as an <b>Anonymous Admin</b> for {cmd_txt}.\n"
        f"Required privilege: <b>{esc(req_text)}</b>\n\n"
        f"Tap the button below to verify your identity and continue."
    )
    return rp.RichPanel(
        blocks=[
            rp.quote("Anonymous Admin Verification", emoji_id=config.MAIN_OWNER_EMOJI_ID, fallback="🕵️"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn("Verify Admin", f"anonv:ok:{token}", style="success", icon=config.ON_ICON),
                rp.btn("Cancel", f"anonv:cancel:{token}", style="danger", icon=config.NAV_CLOSE_EMOJI_ID),
            ),
        ]
    )


async def request_anon_verification(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    *,
    callback: Callable,
    required_right: str | None = None,
    owner_only: bool = False,
    label: str = "",
) -> str:
    """Pause an anonymous admin's command and send a Rich Panel verification card."""
    msg = update.effective_message
    chat = update.effective_chat
    token = secrets.token_hex(5)
    cmd_label = label or ((msg.text or msg.caption or "").strip().split()[0] if msg else "")

    _PENDING.set(
        token,
        {
            "chat_id": chat.id,
            "update": update,
            "args": list(ctx.args or []),
            "callback": callback,
            "required_right": _norm_right_attr(required_right),
            "owner_only": bool(owner_only),
            "label": cmd_label,
        },
    )
    panel = build_verify_panel(token, cmd_label, required_right=required_right, owner_only=owner_only)
    await rp.send_panel(ctx, chat.id, panel, reply_to=msg.message_id if msg else None)
    return token


async def _user_has_privilege(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    user_id: int,
    *,
    required_right: str | None,
    owner_only: bool,
) -> bool:
    if is_bot_owner(user_id):
        return True
    try:
        m = await ctx.bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    if m.status == ChatMemberStatus.OWNER:
        return True
    if owner_only:
        return False
    if m.status != ChatMemberStatus.ADMINISTRATOR:
        return False
    if not required_right:
        return True
    return bool(getattr(m, required_right, False))


async def anonverify_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) != 3:
        await qy.answer()
        return
    action, token = parts[1], parts[2]
    entry = _PENDING.get(token)
    if not entry:
        await qy.answer("⌛ This verification panel has expired.", show_alert=True)
        try:
            await qy.message.delete()
        except TelegramError:
            pass
        return

    chat_id = entry["chat_id"]
    user = qy.from_user

    if action == "cancel":
        ok = await _user_has_privilege(ctx, chat_id, user.id, required_right=None, owner_only=False)
        if not ok:
            await qy.answer("❌ Only group admins can cancel this.", show_alert=True)
            return
        _PENDING.pop(token, None)
        await qy.answer("Cancelled.")
        await rp.edit_panel(qy, rp.quick_panel("Verification Cancelled", "No action was taken.", fallback_emoji="❌"))
        return

    if action == "ok":
        ok = await _user_has_privilege(
            ctx,
            chat_id,
            user.id,
            required_right=entry["required_right"],
            owner_only=entry["owner_only"],
        )
        if not ok:
            req = "the Group Owner" if entry["owner_only"] else "an authorized admin"
            await qy.answer(f"❌ Only {req} can verify this action!", show_alert=True)
            return

        _PENDING.pop(token, None)
        await qy.answer("Verified ✅")
        await rp.edit_panel(
            qy,
            rp.quick_panel(
                "Anonymous Admin Verified",
                f"✅ Verified as {mention(user)} — running <code>{esc(entry['label'] or 'command')}</code>.",
                fallback_emoji="🛡",
            ),
        )

        # Replay the original command with the verified real user
        ctx.args = list(entry["args"])
        verified_update = VerifiedUpdateProxy(entry["update"], user)
        try:
            await entry["callback"](verified_update, ctx)
        except Exception as e:
            log.exception("[anonverify] replay of %s failed: %s", entry["label"], e)
        return

    await qy.answer()


def register(app):
    app.add_handler(CallbackQueryHandler(anonverify_cb, pattern=r"^anonv:"), group=config.PANEL_GROUP)
