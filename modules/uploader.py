"""Uploader module (Images & Text only): /tgm (Catbox/IMGBB/tmpfiles) & /tgt (Pastebin/dpaste)."""
from __future__ import annotations

import base64
import logging
import os
import tempfile
from pathlib import Path

import httpx
from telegram import Update
from telegram.ext import ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, esc, say

log = logging.getLogger("uploader")

HELP_TXT = (
    "<b>📤 Image &amp; Text Uploader</b>\n\n"
    "• <code>/tgm</code> (reply to an <b>image</b>) — uploads the image to Catbox (with IMGBB / tmpfiles fallback) and returns a shareable link.\n"
    "• <code>/tgt &lt;text&gt;</code> (or reply to text) — uploads text to Pastebin / dpaste and returns a shareable link."
)

COMMANDS = [
    ("tgm", "Upload a replied image and get a shareable link"),
    ("tgt", "Upload text to Pastebin / dpaste and get a link"),
]

_CATBOX_URL = "https://catbox.moe/user/api.php"
_IMGBB_URL = "https://api.imgbb.com/1/upload"
_TMPFILES_URL = "https://tmpfiles.org/api/v1/upload"
_PASTEBIN_URL = "https://pastebin.com/api/api_post.php"
_DPASTE_URL = "https://dpaste.org/api/"


async def _upload_catbox(path: Path) -> str:
    headers = {"User-Agent": config.GLOBAL_USER_AGENT}
    async with httpx.AsyncClient(timeout=60.0) as client:
        with path.open("rb") as f:
            resp = await client.post(
                _CATBOX_URL,
                data={"reqtype": "fileupload"},
                files={"fileToUpload": (path.name, f, "application/octet-stream")},
                headers=headers,
            )
    if resp.status_code == 200 and resp.text.strip().startswith("http"):
        return resp.text.strip()
    raise RuntimeError(f"Catbox {resp.status_code}: {resp.text.strip()[:120]}")


async def _upload_imgbb(path: Path) -> str:
    if not config.IMGBB_API_KEY:
        raise RuntimeError("IMGBB_API_KEY not configured")
    encoded = base64.b64encode(path.read_bytes()).decode("utf-8")
    async with httpx.AsyncClient(timeout=60.0) as client:
        resp = await client.post(_IMGBB_URL, data={"key": config.IMGBB_API_KEY, "image": encoded})
    data = resp.json()
    if resp.status_code == 200 and data.get("success"):
        return data["data"]["url"]
    raise RuntimeError(f"IMGBB error: {data}")


async def _upload_tmpfiles(path: Path) -> str:
    headers = {"User-Agent": config.GLOBAL_USER_AGENT}
    async with httpx.AsyncClient(timeout=60.0) as client:
        with path.open("rb") as f:
            resp = await client.post(_TMPFILES_URL, files={"file": (path.name, f)}, headers=headers)
    if resp.status_code in (200, 201):
        try:
            payload = resp.json()
            url = (payload.get("data") or {}).get("url")
            if url:
                return url
        except ValueError:
            pass
    raise RuntimeError(f"tmpfiles {resp.status_code}: {resp.text.strip()[:120]}")


async def _upload_text(title: str, content: str) -> tuple[str, str]:
    async with httpx.AsyncClient(timeout=30.0) as client:
        if config.PASTEBIN_API:
            resp = await client.post(
                _PASTEBIN_URL,
                data={
                    "api_dev_key": config.PASTEBIN_API,
                    "api_option": "paste",
                    "api_paste_code": content,
                    "api_paste_name": title,
                    "api_paste_private": 1,
                },
            )
            if resp.status_code == 200 and resp.text.strip().startswith("http"):
                return resp.text.strip(), "Pastebin"
        # Automatic zero-config fallback: dpaste.org
        resp = await client.post(
            _DPASTE_URL,
            data={"content": content, "syntax": "text", "expiry_days": 7, "format": "url"},
            headers={"User-Agent": config.GLOBAL_USER_AGENT},
        )
        if resp.status_code in (200, 201) and resp.text.strip().startswith("http"):
            return resp.text.strip(), "dpaste"
        raise RuntimeError(f"Paste upload failed ({resp.status_code}): {resp.text.strip()[:120]}")


def _extract_image_file(reply_msg) -> tuple[str | None, str]:
    """Accept ONLY images (photo or image/* document)."""
    if reply_msg.photo:
        return reply_msg.photo[-1].file_id, "image.jpg"
    doc = reply_msg.document
    if doc and (doc.mime_type or "").lower().startswith("image/"):
        return doc.file_id, doc.file_name or "image.png"
    return None, ""


async def tgm_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    reply = msg.reply_to_message
    if not reply:
        await say(ctx, chat.id, T("<blockquote>Please reply to an <b>image</b> with <code>/tgm</code>.</blockquote>"), reply_to=msg.message_id)
        return

    file_id, fname = _extract_image_file(reply)
    if not file_id:
        await say(ctx, chat.id, T("<blockquote>⚠️ <code>/tgm</code> only supports <b>images</b> (photo or image file).</blockquote>"), reply_to=msg.message_id)
        return

    status = await say(ctx, chat.id, T("<blockquote>📥 Downloading image...</blockquote>"), reply_to=msg.message_id)
    with tempfile.TemporaryDirectory(prefix="tgm_") as td:
        dst = Path(td) / fname
        try:
            tg_file = await ctx.bot.get_file(file_id)
            await tg_file.download_to_drive(custom_path=str(dst))
            await status.edit_text(T("<blockquote>📤 Uploading image...</blockquote>"), parse_mode="HTML")

            upload_link, service = None, ""
            errors: list[str] = []
            for name, fn in (("Catbox", _upload_catbox), ("IMGBB", _upload_imgbb), ("tmpfiles", _upload_tmpfiles)):
                try:
                    upload_link = await fn(dst)
                    service = name
                    break
                except Exception as e:
                    errors.append(f"{name}: {e}")

            if not upload_link:
                raise RuntimeError("; ".join(errors))

            share_url = f"https://telegram.me/share/url?url={upload_link}"
            panel = rp.quick_panel(
                f"Image Uploaded ({service})",
                f'🔗 Direct Link: <a href="{esc(upload_link)}">{esc(upload_link)}</a>',
                buttons=[
                    rp.row(
                        rp.btn("🔗 Share Link", url=share_url, style="primary"),
                        rp.btn("Open Image", url=upload_link, style="success"),
                    )
                ],
                fallback_emoji="📤",
            )
            html_text, markup = panel.to_html_and_markup()
            await status.edit_text(html_text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:
            log.warning("tgm upload failed: %s", e)
            await status.edit_text(T("<blockquote>❌ Failed to upload image. Please try again later.</blockquote>"), parse_mode="HTML")


async def tgt_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if msg.reply_to_message and (msg.reply_to_message.text or msg.reply_to_message.caption):
        content = msg.reply_to_message.text or msg.reply_to_message.caption
    elif ctx.args:
        content = " ".join(ctx.args)
    else:
        await say(ctx, chat.id, T("<blockquote>Reply to a text message or use <code>/tgt &lt;text&gt;</code>.</blockquote>"), reply_to=msg.message_id)
        return

    status = await say(ctx, chat.id, T("<blockquote>📤 Uploading text...</blockquote>"), reply_to=msg.message_id)
    try:
        link, service = await _upload_text(f"Uploaded by {user.first_name}", content)
        share_url = f"https://telegram.me/share/url?url={link}"
        panel = rp.quick_panel(
            f"Text Uploaded ({service})",
            f'🔗 Paste Link: <a href="{esc(link)}">{esc(link)}</a>',
            buttons=[
                rp.row(
                    rp.btn("🔗 Share Link", url=share_url, style="primary"),
                    rp.btn("Open Paste", url=link, style="success"),
                )
            ],
            fallback_emoji="📝",
        )
        html_text, markup = panel.to_html_and_markup()
        await status.edit_text(html_text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except Exception as e:
        await status.edit_text(T(f"<blockquote>❌ Failed to upload text: <code>{esc(e)}</code></blockquote>"), parse_mode="HTML")


def register(app):
    dual_command(app, "tgm", tgm_cmd, group_only=False)
    dual_command(app, "tgt", tgt_cmd, group_only=False)
