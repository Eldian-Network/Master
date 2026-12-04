"""Stickers & Memify Module (Pure PTB v22 Sticker API + Pillow + ffmpeg + Rich Panels).

Commands:
  /kang [pack_num] [emoji]    - Add photo, sticker, GIF, video, or image URL to your personal sticker pack
  /unkang                     - Remove a sticker from your own pack
  /getsticker                 - Download a static sticker as a crisp PNG file
  /getvidsticker              - Download a video sticker as an MP4 animation
  /getvideo                   - Download a GIF/animation as an MP4 video
  /stickerid                  - Get the Telegram file_id of a sticker
  /stickerinfo / /stinfo      - Show full sticker metadata + Add Pack button
  /mmf / /memify <top>;<bot>  - Add meme captions to photos, static stickers, or video stickers
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import tempfile
import textwrap
import uuid
from contextlib import suppress
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont
from telegram import InputFile, InputSticker, ReplyParameters, Update
from telegram.constants import ParseMode, StickerFormat
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

import config
import rich_panel as rp
from common import T, dual_command, esc, say

log = logging.getLogger("stickers")

# Broad Unicode emoji matcher (covers standard, pictographs, dingbats, symbols, regional flags)
_EMOJI_RE = re.compile(
    "["
    "\U0001F1E0-\U0001F1FF"
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\u2600-\u26FF"
    "\u2700-\u27BF"
    "]"
    "(?:\ufe0f|\u200d[\U0001F1E0-\U0001FAFF\u2600-\u27BF])*"
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_FONT_CANDIDATES = (
    str(config.BASE_DIR / "fonts" / "default.ttf"),
    str(config.BASE_DIR / "data" / "default.ttf"),
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Supplemental/Impact.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)

HELP_TXT = (
    "<b>🎨 Stickers &amp; Memify</b>\n\n"
    "<b>Manage Sticker Packs:</b>\n"
    "• <code>/kang [pack_num] [emoji]</code> — add replied photo, sticker, GIF, video, or URL to your pack\n"
    "• <code>/unkang</code> — remove a sticker from your own pack\n\n"
    "<b>Extract &amp; Inspect Stickers:</b>\n"
    "• <code>/getsticker</code> — download static sticker as PNG\n"
    "• <code>/getvidsticker</code> — download video sticker as MP4\n"
    "• <code>/getvideo</code> — convert replied GIF to video\n"
    "• <code>/stickerid</code> — copy a sticker's file ID\n"
    "• <code>/stickerinfo</code> (or <code>/stinfo</code>) — full sticker details &amp; pack link\n\n"
    "<b>Memify:</b>\n"
    "• <code>/mmf &lt;top&gt;;&lt;bottom&gt; [-back color]</code> — add meme captions to a photo, sticker, or video sticker"
)

COMMANDS = [
    ("kang", "Add photo, sticker, GIF, or video to your sticker pack"),
    ("unkang", "Remove a sticker from your own pack"),
    ("getsticker", "Download a static sticker as PNG"),
    ("getvidsticker", "Download a video sticker as MP4"),
    ("getvideo", "Download a GIF as an MP4 video"),
    ("stickerid", "Get a sticker's file ID"),
    ("stickerinfo", "Get detailed sticker info & pack link"),
    ("mmf", "Add meme text to a photo, sticker, or video sticker"),
]


def _extract_emojis(text: str) -> list[str]:
    found = _EMOJI_RE.findall(text or "")
    out: list[str] = []
    for em in found:
        if em not in out:
            out.append(em)
        if len(out) >= 20:
            break
    return out


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = max(14, int(size))
    for path in _FONT_CANDIDATES:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except Exception:
        return ImageFont.load_default()


def resize_image_for_sticker(src_path: str, out_dir: str) -> str:
    """Resize image to Telegram static sticker spec (longest side = 512px, RGBA PNG)."""
    with Image.open(src_path) as im:
        im = im.convert("RGBA")
        max_side = 512
        scale = max_side / max(im.width, im.height, 1)
        new_w = max(1, min(512, round(im.width * scale)))
        new_h = max(1, min(512, round(im.height * scale)))
        if new_w != 512 and new_h != 512:
            if im.width >= im.height:
                new_w = 512
            else:
                new_h = 512
        im = im.resize((new_w, new_h), Image.LANCZOS)
        out_path = os.path.join(out_dir, f"st_{uuid.uuid4().hex[:8]}.png")
        im.save(out_path, "PNG", optimize=True)
        return out_path


async def convert_video_for_sticker(src_path: str, out_dir: str) -> str | None:
    """Convert video/GIF to Telegram video sticker spec (.webm VP9, <=3s, <=512px, no audio, <=256KB)."""
    if not shutil.which("ffmpeg"):
        return None
    out_path = os.path.join(out_dir, f"vid_{uuid.uuid4().hex[:8]}.webm")
    scale_vf = "fps=30,scale='if(gte(iw,ih),512,-2)':'if(gte(iw,ih),-2,512)':flags=lanczos"

    for bitrate in ("420k", "220k", "140k"):
        cmd = [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-i",
            src_path,
            "-t",
            "00:00:02.95",
            "-vf",
            scale_vf,
            "-c:v",
            "libvpx-vp9",
            "-b:v",
            bitrate,
            "-deadline",
            "realtime",
            "-cpu-used",
            "5",
            "-an",
            out_path,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.communicate()
        if proc.returncode == 0 and os.path.isfile(out_path):
            if os.path.getsize(out_path) <= 255 * 1024 or bitrate == "140k":
                return out_path
    return None


def _render_memify_overlay(width: int, height: int, text: str, bg_color: str | None = None) -> Image.Image:
    """Render top/bottom meme captions onto a transparent RGBA canvas of (width, height)."""
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font_size = max(18, int((66 / 640) * width))
    font = _load_font(font_size)

    if ";" in text:
        upper_text, lower_text = text.split(";", 1)
    else:
        upper_text, lower_text = text, ""
    upper_text = upper_text.strip()
    lower_text = lower_text.strip()

    wrap_chars = max(10, int(width / max(font_size * 0.58, 1)))

    def _draw_outlined(pos: tuple[float, float], line: str):
        x, y = pos
        stroke = max(2, font_size // 18)
        for dx in range(-stroke, stroke + 1):
            for dy in range(-stroke, stroke + 1):
                if dx or dy:
                    draw.text((x + dx, y + dy), line, font=font, fill=(0, 0, 0, 255))
        draw.text((x, y), line, font=font, fill=(255, 255, 255, 255))

    def _measure_lines(lines: list[str]) -> list[tuple[str, int, int]]:
        measured = []
        for ln in lines:
            bbox = draw.textbbox((0, 0), ln, font=font)
            measured.append((ln, bbox[2] - bbox[0], bbox[3] - bbox[1]))
        return measured

    def _draw_block(lines: list[str], top: bool):
        if not lines:
            return
        measured = _measure_lines(lines)
        gap = max(6, font_size // 6)
        total_h = sum(h for _, _, h in measured) + gap * max(0, len(measured) - 1)
        y = 14 if top else max(10, height - total_h - 18)
        for ln, tw, th in measured:
            x = max(6, (width - tw) / 2)
            if bg_color:
                try:
                    draw.rounded_rectangle(
                        [x - 8, y - 4, x + tw + 8, y + th + 6],
                        radius=8,
                        fill=bg_color,
                    )
                except ValueError:
                    pass
            _draw_outlined((x, y), ln)
            y += th + gap

    if upper_text:
        _draw_block(textwrap.wrap(upper_text, width=wrap_chars), top=True)
    if lower_text:
        _draw_block(textwrap.wrap(lower_text, width=wrap_chars), top=False)
    return overlay


def memify_image_sync(src_path: str, text: str, bg_color: str | None, out_dir: str) -> str:
    """Apply meme caption overlay onto a photo/static sticker and save as .webp."""
    with Image.open(src_path) as base:
        rgba = base.convert("RGBA")
        # Cap huge images at 1024px so sticker/document size stays crisp & fast
        if max(rgba.width, rgba.height) > 1024:
            rgba.thumbnail((1024, 1024), Image.LANCZOS)
        overlay = _render_memify_overlay(rgba.width, rgba.height, text, bg_color)
        merged = Image.alpha_composite(rgba, overlay)
        out_path = os.path.join(out_dir, f"mmf_{uuid.uuid4().hex[:8]}.webp")
        merged.save(out_path, "WEBP", quality=92)
        return out_path


async def memify_video(src_path: str, text: str, bg_color: str | None, out_dir: str) -> str | None:
    """Apply PIL-rendered meme caption overlay onto a video/video sticker via ffmpeg -> .webm."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return None
    probe = await asyncio.create_subprocess_exec(
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height",
        "-of",
        "csv=p=0:s=x",
        src_path,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_b, _ = await probe.communicate()
    w, h = 512, 512
    try:
        dims = out_b.decode().strip().splitlines()[0].split("x")
        w, h = max(64, int(dims[0])), max(64, int(dims[1]))
    except Exception:
        pass

    overlay_path = os.path.join(out_dir, f"ov_{uuid.uuid4().hex[:8]}.png")
    overlay_img = await asyncio.to_thread(_render_memify_overlay, w, h, text, bg_color)
    await asyncio.to_thread(overlay_img.save, overlay_path, "PNG")

    out_path = os.path.join(out_dir, f"mmf_{uuid.uuid4().hex[:8]}.webm")
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-y",
        "-i",
        src_path,
        "-i",
        overlay_path,
        "-t",
        "00:00:02.95",
        "-filter_complex",
        "[0:v][1:v]overlay=0:0,scale='if(gte(iw,ih),512,-2)':'if(gte(iw,ih),-2,512)'",
        "-c:v",
        "libvpx-vp9",
        "-b:v",
        "380k",
        "-deadline",
        "realtime",
        "-cpu-used",
        "5",
        "-an",
        out_path,
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()
    return out_path if proc.returncode == 0 and os.path.isfile(out_path) else None


def _status_id(sent_msg) -> int | None:
    if sent_msg is None:
        return None
    if isinstance(sent_msg, dict):
        return sent_msg.get("message_id")
    return getattr(sent_msg, "message_id", None)


async def _edit_status(bot, chat_id: int, msg_id: int | None, panel: rp.RichPanel) -> None:
    if not msg_id:
        return
    with suppress(Exception):
        await rp.edit_message_panel(bot, chat_id, msg_id, panel)


# ───────────────────────── /getsticker ─────────────────────────
async def getsticker_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not rep.sticker:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Get Sticker", "Please reply to a static sticker to download it as PNG.", fallback_emoji="🎨"),
            reply_to=msg.message_id,
        )
        return
    st = rep.sticker
    if st.is_animated:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Unsupported", "Animated (.tgs) stickers cannot be exported as PNG.", fallback_emoji="⚠️"),
            reply_to=msg.message_id,
        )
        return
    if st.is_video:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Video Sticker", "Use <code>/getvidsticker</code> for video stickers.", fallback_emoji="🎬"),
            reply_to=msg.message_id,
        )
        return

    with tempfile.TemporaryDirectory() as td:
        raw_path = os.path.join(td, "sticker.webp")
        tg_file = await ctx.bot.get_file(st.file_id)
        await tg_file.download_to_drive(custom_path=raw_path)
        png_path = os.path.join(td, f"{st.set_name or 'sticker'}.png")

        def _to_png():
            with Image.open(raw_path) as im:
                im.convert("RGBA").save(png_path, "PNG")

        await asyncio.to_thread(_to_png)
        cap = T(
            f"<blockquote><b>Emoji:</b> {esc(st.emoji or '—')}\n"
            f"<b>Sticker ID:</b> <code>{esc(st.file_id)}</code>\n"
            f"<b>Pack:</b> <code>{esc(st.set_name or 'N/A')}</code></blockquote>"
        )
        with open(png_path, "rb") as fh:
            await ctx.bot.send_document(
                chat.id,
                document=fh,
                filename=os.path.basename(png_path),
                caption=cap,
                parse_mode=ParseMode.HTML,
                reply_parameters=ReplyParameters(message_id=rep.message_id, allow_sending_without_reply=True),
            )


# ───────────────────────── /getvidsticker ─────────────────────────
async def getvidsticker_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not rep.sticker:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Get Video Sticker", "Please reply to a video sticker to export its MP4.", fallback_emoji="🎬"),
            reply_to=msg.message_id,
        )
        return
    if not rep.sticker.is_video:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Static Sticker", "Use <code>/getsticker</code> if the sticker is not a video sticker.", fallback_emoji="🎨"),
            reply_to=msg.message_id,
        )
        return

    with tempfile.TemporaryDirectory() as td:
        webm_path = os.path.join(td, "sticker.webm")
        mp4_path = os.path.join(td, "sticker.mp4")
        tg_file = await ctx.bot.get_file(rep.sticker.file_id)
        await tg_file.download_to_drive(custom_path=webm_path)
        send_path = webm_path
        if shutil.which("ffmpeg"):
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-loglevel",
                "error",
                "-y",
                "-i",
                webm_path,
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-an",
                mp4_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if proc.returncode == 0 and os.path.isfile(mp4_path):
                send_path = mp4_path
        with open(send_path, "rb") as fh:
            await ctx.bot.send_animation(
                chat.id,
                animation=fh,
                filename=os.path.basename(send_path),
                reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
            )


# ───────────────────────── /getvideo ─────────────────────────
async def getvideo_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not rep.animation:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Get Video", "Please reply to a GIF/animation to download it as an MP4 video.", fallback_emoji="🎬"),
            reply_to=msg.message_id,
        )
        return
    with tempfile.TemporaryDirectory() as td:
        out_path = os.path.join(td, "video.mp4")
        tg_file = await ctx.bot.get_file(rep.animation.file_id)
        await tg_file.download_to_drive(custom_path=out_path)
        with open(out_path, "rb") as fh:
            await ctx.bot.send_video(
                chat.id,
                video=fh,
                filename="video.mp4",
                reply_parameters=ReplyParameters(message_id=msg.message_id, allow_sending_without_reply=True),
            )


# ───────────────────────── /stickerid & /stickerinfo ─────────────────────────
async def stickerid_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not rep.sticker:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Sticker ID", "Please reply to a sticker to get its File ID.", fallback_emoji="🎨"),
            reply_to=msg.message_id,
        )
        return
    st = rep.sticker
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel(
            "Sticker ID",
            f"• <b>File ID:</b> <code>{esc(st.file_id)}</code>\n"
            f"• <b>Unique ID:</b> <code>{esc(st.file_unique_id)}</code>",
            fallback_emoji="✨",
        ),
        reply_to=msg.message_id,
    )


async def stickerinfo_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not rep.sticker:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Sticker Info", "Please reply to a sticker to inspect its information.", fallback_emoji="🎨"),
            reply_to=msg.message_id,
        )
        return
    st = rep.sticker
    st_type = "Animated" if st.is_animated else ("Video" if st.is_video else "Static")
    body = (
        f"• <b>File ID:</b> <code>{esc(st.file_id)}</code>\n"
        f"• <b>Unique ID:</b> <code>{esc(st.file_unique_id)}</code>\n"
        f"• <b>Type:</b> <code>{st_type}</code>\n"
        f"• <b>Size:</b> <code>{st.width}×{st.height}</code>\n"
        f"• <b>Emoji:</b> {esc(st.emoji or 'N/A')}\n"
        f"• <b>Pack Name:</b> <code>{esc(st.set_name or 'N/A')}</code>"
    )
    btns = (
        [rp.row(rp.btn("Add Sticker Pack", url=f"https://t.me/addstickers/{st.set_name}", style="success", icon=config.PREMIUM_EMOJIS["✨"]))]
        if st.set_name
        else None
    )
    await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Sticker Information", body, buttons=btns, fallback_emoji="🎨", include_footer=True),
        reply_to=msg.message_id,
    )


# ───────────────────────── /unkang ─────────────────────────
async def unkang_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    rep = msg.reply_to_message
    if not rep or not rep.sticker:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Unkang Usage", "Reply to a sticker from your own pack to remove it.", fallback_emoji="🗑️"),
            reply_to=msg.message_id,
        )
        return
    st = rep.sticker
    me = ctx.application.bot_data.get("me") or await ctx.bot.get_me()
    set_name = st.set_name or ""
    if str(user.id) not in set_name or not set_name.lower().endswith(f"_by_{me.username.lower()}"):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Not Your Pack", "This sticker does not belong to your sticker pack created by me.", fallback_emoji="🔐"),
            reply_to=msg.message_id,
        )
        return

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Removing Sticker", "🔄 Removing sticker from your pack...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    sid = _status_id(status)
    try:
        await ctx.bot.delete_sticker_from_set(st.file_id)
        await _edit_status(
            ctx.bot,
            chat.id,
            sid,
            rp.quick_panel(
                "Sticker Removed",
                f"✨ Sticker removed from <code>{esc(set_name)}</code>!",
                buttons=[rp.row(rp.btn("View Sticker Pack", url=f"https://t.me/addstickers/{set_name}", style="primary"))],
                fallback_emoji="✨",
            ),
        )
    except TelegramError as e:
        await _edit_status(
            ctx.bot,
            chat.id,
            sid,
            rp.quick_panel("Remove Failed", f"❌ Could not remove sticker: <code>{esc(e)}</code>", fallback_emoji="🔥"),
        )


# ───────────────────────── /kang ─────────────────────────
async def kang_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if msg.sender_chat and not user:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Cannot Kang Anonymously", "Switch off anonymous admin mode to kang stickers.", fallback_emoji="🔐"),
            reply_to=msg.message_id,
        )
        return

    me = ctx.application.bot_data.get("me") or await ctx.bot.get_me()
    bot_uname = me.username
    rep = msg.reply_to_message
    args = list(ctx.args or [])

    url_arg = None
    if not (rep and (rep.photo or rep.sticker or rep.video or rep.animation or rep.document)):
        full_text = " ".join(args)
        m_url = _URL_RE.search(full_text)
        if m_url:
            url_arg = m_url.group(0)
            args = [a for a in args if a != url_arg]
        else:
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel(
                    "Kang Sticker",
                    "Reply to a <b>photo, sticker, GIF, or video</b> (or pass an image URL) with <code>/kang [pack_num] [emoji]</code>!",
                    fallback_emoji="🎨",
                ),
                reply_to=msg.message_id,
            )
            return

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Kanging Sticker", "🔄 Processing media for your sticker pack...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    sid = _status_id(status)

    packnum = 0
    if args and args[0].isdigit() and int(args[0]) > 0:
        packnum = int(args.pop(0))

    sticker_emojis = _extract_emojis(" ".join(args))
    resize = False
    animated = False
    videos = False
    convert = False
    src_file_id: str | None = None
    src_ext = ".png"

    if rep and not url_arg:
        if rep.photo:
            src_file_id = rep.photo[-1].file_id
            resize = True
            src_ext = ".jpg"
        elif rep.sticker:
            st = rep.sticker
            src_file_id = st.file_id
            if not sticker_emojis and st.emoji:
                sticker_emojis = [st.emoji]
            if st.is_animated:
                animated = True
                src_ext = ".tgs"
            elif st.is_video:
                videos = True
                src_ext = ".webm"
            else:
                resize = True
                src_ext = ".webp"
        elif rep.animation:
            src_file_id = rep.animation.file_id
            videos = True
            convert = True
            src_ext = ".mp4"
        elif rep.video:
            src_file_id = rep.video.file_id
            videos = True
            convert = True
            src_ext = ".mp4"
        elif rep.document:
            mime = (rep.document.mime_type or "").lower()
            fname = (rep.document.file_name or "").lower()
            src_file_id = rep.document.file_id
            if "image" in mime or fname.endswith((".png", ".jpg", ".jpeg", ".webp")):
                resize = True
                src_ext = Path(fname).suffix or ".png"
            elif "video" in mime or fname.endswith((".mp4", ".webm", ".gif", ".mov")):
                videos = True
                convert = not fname.endswith(".webm")
                src_ext = Path(fname).suffix or ".mp4"
            elif "tgsticker" in mime or fname.endswith(".tgs"):
                animated = True
                src_ext = ".tgs"
            else:
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Unsupported Media", "Unable to kang this document type.", fallback_emoji="⚠️"),
                )
                return
    else:
        resize = True

    if not sticker_emojis:
        sticker_emojis = ["✨"]

    pack_prefix = "anim" if animated else ("vid" if videos else "a")
    st_format = StickerFormat.ANIMATED if animated else (StickerFormat.VIDEO if videos else StickerFormat.STATIC)
    max_stickers = 50 if (animated or videos) else 120

    def _pack_name(num: int) -> str:
        return f"{pack_prefix}{num}_{user.id}_by_{bot_uname}" if num > 0 else f"{pack_prefix}_{user.id}_by_{bot_uname}"

    with tempfile.TemporaryDirectory() as td:
        raw_path = os.path.join(td, f"src{src_ext}")
        try:
            if url_arg:
                async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers={"User-Agent": config.GLOBAL_USER_AGENT}) as hc:
                    r = await hc.get(url_arg)
                    r.raise_for_status()
                    with open(raw_path, "wb") as fh:
                        fh.write(r.content)
            else:
                tg_file = await ctx.bot.get_file(src_file_id)
                await tg_file.download_to_drive(custom_path=raw_path)

            final_path = raw_path
            if resize:
                final_path = await asyncio.to_thread(resize_image_for_sticker, raw_path, td)
            elif convert:
                conv = await convert_video_for_sticker(raw_path, td)
                if not conv:
                    await _edit_status(
                        ctx.bot,
                        chat.id,
                        sid,
                        rp.quick_panel("Conversion Failed", "❌ Could not convert video/GIF (ensure <code>ffmpeg</code> is installed).", fallback_emoji="🔥"),
                    )
                    return
                final_path = conv

            packname = _pack_name(packnum)
            pack_exists = False
            while True:
                try:
                    ss = await ctx.bot.get_sticker_set(packname)
                    if len(ss.stickers) >= max_stickers:
                        packnum += 1
                        packname = _pack_name(packnum)
                    else:
                        pack_exists = True
                        break
                except BadRequest as e:
                    if "stickerset_invalid" in str(e).lower() or "invalid" in str(e).lower():
                        pack_exists = False
                        break
                    raise

            with open(final_path, "rb") as fh:
                payload = fh.read()
            inp_sticker = InputSticker(sticker=payload, emoji_list=sticker_emojis, format=st_format)

            if pack_exists:
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Kanging Sticker", "🔄 Adding to your existing sticker pack...", fallback_emoji="🔄"),
                )
                await ctx.bot.add_sticker_to_set(user_id=user.id, name=packname, sticker=inp_sticker)
            else:
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Kanging Sticker", "🔄 Creating a new sticker pack for you...", fallback_emoji="🔄"),
                )
                first = (user.first_name or "User")[:36]
                stkr_title = f"{first}'s"
                if animated:
                    stkr_title += " Animated Pack"
                elif videos:
                    stkr_title += " Video Pack"
                else:
                    stkr_title += " Pack"
                if packnum > 0:
                    stkr_title += f" v{packnum}"
                stkr_title = f"{stkr_title} • @{bot_uname}"[:64]
                await ctx.bot.create_new_sticker_set(
                    user_id=user.id,
                    name=packname,
                    title=stkr_title,
                    stickers=[inp_sticker],
                )

            em_disp = "".join(sticker_emojis[:3])
            await _edit_status(
                ctx.bot,
                chat.id,
                sid,
                rp.quick_panel(
                    "Sticker Added!",
                    f"• <b>Emoji:</b> {esc(em_disp)}\n"
                    f"• <b>Pack:</b> <code>{esc(packname)}</code>\n"
                    f"• <b>Type:</b> <code>{st_format.value.title()}</code>",
                    buttons=[
                        rp.row(
                            rp.btn(
                                "View Sticker Pack",
                                url=f"https://t.me/addstickers/{packname}",
                                style="success",
                                icon=config.PREMIUM_EMOJIS["✨"],
                            )
                        )
                    ],
                    fallback_emoji="✨",
                    include_footer=True,
                ),
            )
        except BadRequest as e:
            low = str(e).lower()
            if any(k in low for k in ("peer_id_invalid", "user_id_invalid", "bot was blocked", "initiate")):
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel(
                        "Start Bot First",
                        "Please start me in DM once so Telegram lets me create your personal sticker pack!",
                        buttons=[rp.row(rp.btn("Start in PM", url=f"https://t.me/{bot_uname}?start=help", style="primary"))],
                        fallback_emoji="🔐",
                    ),
                )
            elif "stickers_too_much" in low or "full" in low:
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Pack Full", "Your sticker pack is full. Pass a new pack number like <code>/kang 2</code>.", fallback_emoji="⚠️"),
                )
            else:
                await _edit_status(
                    ctx.bot,
                    chat.id,
                    sid,
                    rp.quick_panel("Kang Failed", f"❌ <code>{esc(e)}</code>", fallback_emoji="🔥"),
                )
        except Exception as e:
            await _edit_status(
                ctx.bot,
                chat.id,
                sid,
                rp.quick_panel("Kang Failed", f"❌ <code>{esc(e)}</code>", fallback_emoji="🔥"),
            )


# ───────────────────────── /mmf / /memify ─────────────────────────
async def mmf_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    rep = msg.reply_to_message
    if not rep or not (rep.photo or rep.sticker or rep.animation or rep.video or rep.document):
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel(
                "Memify Usage",
                "Reply to a photo, sticker, or video sticker with:\n<code>/mmf top text ; bottom text</code>\n"
                "Optional background highlight: <code>-back black</code>",
                fallback_emoji="🎨",
            ),
            reply_to=msg.message_id,
        )
        return

    raw_cmd = (msg.text or msg.caption or "").split(None, 1)
    command_text = raw_cmd[1].strip() if len(raw_cmd) > 1 else ""
    if not command_text:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Memify Usage", "Usage: <code>/mmf top text ; bottom text</code>", fallback_emoji="🎨"),
            reply_to=msg.message_id,
        )
        return

    bg_color = None
    if "-back" in command_text:
        p = command_text.split("-back", 1)
        text = p[0].strip()
        tail = p[1].strip().split()
        bg_color = tail[0] if tail else None
    else:
        text = command_text

    if not text:
        await rp.send_panel(
            ctx,
            chat.id,
            rp.quick_panel("Memify Usage", "Please provide caption text before <code>-back</code>.", fallback_emoji="⚠️"),
            reply_to=msg.message_id,
        )
        return

    is_vid = False
    fid = None
    ext = ".png"
    if rep.photo:
        fid = rep.photo[-1].file_id
        ext = ".jpg"
    elif rep.sticker:
        if rep.sticker.is_animated:
            await rp.send_panel(
                ctx,
                chat.id,
                rp.quick_panel("Unsupported", "Animated (.tgs) stickers cannot be memified.", fallback_emoji="⚠️"),
                reply_to=msg.message_id,
            )
            return
        fid = rep.sticker.file_id
        is_vid = bool(rep.sticker.is_video)
        ext = ".webm" if is_vid else ".webp"
    elif rep.animation:
        fid = rep.animation.file_id
        is_vid = True
        ext = ".mp4"
    elif rep.video:
        fid = rep.video.file_id
        is_vid = True
        ext = ".mp4"
    elif rep.document:
        mime = (rep.document.mime_type or "").lower()
        fid = rep.document.file_id
        is_vid = "video" in mime
        ext = ".mp4" if is_vid else ".png"

    status = await rp.send_panel(
        ctx,
        chat.id,
        rp.quick_panel("Memifying", "🔄 Rendering meme captions...", fallback_emoji="🔄"),
        reply_to=msg.message_id,
    )
    sid = _status_id(status)

    with tempfile.TemporaryDirectory() as td:
        in_path = os.path.join(td, f"in{ext}")
        try:
            tg_file = await ctx.bot.get_file(fid)
            await tg_file.download_to_drive(custom_path=in_path)
            if is_vid:
                out_path = await memify_video(in_path, text, bg_color, td)
                if not out_path:
                    await _edit_status(
                        ctx.bot,
                        chat.id,
                        sid,
                        rp.quick_panel("Memify Failed", "❌ Video memify requires <code>ffmpeg</code>.", fallback_emoji="🔥"),
                    )
                    return
                with open(out_path, "rb") as fh:
                    await ctx.bot.send_sticker(
                        chat.id,
                        sticker=fh,
                        emoji="🌐",
                        reply_parameters=ReplyParameters(message_id=rep.message_id, allow_sending_without_reply=True),
                    )
            else:
                out_path = await asyncio.to_thread(memify_image_sync, in_path, text, bg_color, td)
                with open(out_path, "rb") as fh:
                    await ctx.bot.send_sticker(
                        chat.id,
                        sticker=fh,
                        reply_parameters=ReplyParameters(message_id=rep.message_id, allow_sending_without_reply=True),
                    )
            if sid:
                with suppress(TelegramError):
                    await ctx.bot.delete_message(chat.id, sid)
        except Exception as e:
            await _edit_status(
                ctx.bot,
                chat.id,
                sid,
                rp.quick_panel("Memify Failed", f"❌ <code>{esc(e)}</code>", fallback_emoji="🔥"),
            )


def register(app):
    dual_command(app, "kang", kang_cmd, group_only=False)
    dual_command(app, "unkang", unkang_cmd, group_only=False)
    dual_command(app, "getsticker", getsticker_cmd, group_only=False)
    dual_command(app, "getvidsticker", getvidsticker_cmd, group_only=False)
    dual_command(app, "getvideo", getvideo_cmd, group_only=False)
    dual_command(app, "stickerid", stickerid_cmd, group_only=False)
    dual_command(app, ["stickerinfo", "stinfo"], stickerinfo_cmd, group_only=False)
    dual_command(app, ["mmf", "memify"], mmf_cmd, group_only=False)
