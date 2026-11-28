"""NSFW Guard — dual-model explicit media filter (photo / sticker / GIF / video) with Rich Panels."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
import urllib.request
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from telegram import ChatPermissions, Update
from telegram.constants import ChatMemberStatus, ChatType
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, ContextTypes, MessageHandler, filters

import config
import database as dbase
import rich_panel as rp
from common import F, T, dual_command, is_anon_admin, pe, say

log = logging.getLogger("nsfw")

OWNER_IDS = config.OWNERS

# ----------------------------------------------------------------------------
# SETTINGS (env overridable)
# ----------------------------------------------------------------------------
WORKERS = int(os.getenv("NSFW_WORKERS", "2"))
MAX_QUEUE = int(os.getenv("NSFW_MAX_QUEUE", "40"))
MAX_BYTES = int(os.getenv("NSFW_MAX_MB", "40")) * 1024 * 1024
NOTICE_TTL = int(os.getenv("NSFW_NOTICE_TTL", "180"))
ALERT_TTL = int(os.getenv("NSFW_ALERT_TTL", "900"))
VIDEO_FRAMES = int(os.getenv("NSFW_FRAMES", "4"))
AUTO_DELETE_GRAY = os.getenv("NSFW_AUTO_DELETE_GRAY", "1") == "1"
MIN_AREA = 0.004
LIST_CAP = 1500
CACHE_CAP = 30000
NSFW_GROUP = config.NSFW_GROUP

MUTE_STRIKES = int(os.getenv("NSFW_MUTE_STRIKES", "3"))
MUTE_WINDOW = int(os.getenv("NSFW_MUTE_WINDOW", "10"))
MUTE_SECONDS = int(os.getenv("NSFW_MUTE_SECONDS", "0"))
UNMUTE_ICON = config.UNMUTE_ICON
ON_ICON = config.ON_ICON

CLF_ENABLED = os.getenv("NSFW_CLASSIFIER", "1") == "1"
CLF_MODEL = os.getenv("NSFW_CLF_MODEL", "inception_v3")
CLF_MODELS = {
    "inception_v3": ("https://huggingface.co/deepghs/imgutils-models/resolve/main/nsfw/inception_v3.onnx", 299),
    "nsfwjs": ("https://huggingface.co/deepghs/imgutils-models/resolve/main/nsfw/nsfwjs.onnx", 224),
}
MODEL_DIR = os.getenv("NSFW_MODEL_DIR", str(config.MODELS_DIR))
CLF_LABELS = ["drawings", "hentai", "neutral", "porn", "sexy"]
CLF_HARD = float(os.getenv("NSFW_CLF_HARD", "0.80"))
CLF_SOFT = float(os.getenv("NSFW_CLF_SOFT", "0.60"))

BASE_HARD = {"genital": 0.65, "anus": 0.65, "breast": 0.70, "butt": 0.78}
LEVEL_ADJ = {"low": 0.10, "normal": 0.0, "high": -0.08}
STICKER_ADJ = 0.07

LABELS = {
    "FEMALE_BREAST_EXPOSED": "breast",
    "FEMALE_GENITALIA_EXPOSED": "genital",
    "MALE_GENITALIA_EXPOSED": "genital",
    "ANUS_EXPOSED": "anus",
    "BUTTOCKS_EXPOSED": "butt",
    "EXPOSED_BREAST_F": "breast",
    "EXPOSED_GENITALIA_F": "genital",
    "EXPOSED_GENITALIA_M": "genital",
    "EXPOSED_ANUS": "anus",
    "EXPOSED_BUTTOCKS": "butt",
}

HELP_TXT = (
    "<b>🔞 NSFW Guard</b>\n"
    "Detects and deletes explicit photos, stickers, GIFs and videos using dual AI models "
    "(NudeNet + GantMan ONNX). Normal stickers, cartoons and selfies stay safe.\n\n"
    "<b>Admin commands</b>\n"
    "• <code>/nsfw</code> — open interactive NSFW status panel\n"
    "• <code>/nsfw on</code> | <code>off</code> — enable / disable\n"
    "• <code>/nsfw delete on|off</code> — toggle deleting explicit media\n"
    "• <code>/nsfw mode none|warn|mute|ban</code> — penalty action (+ Delete ON/OFF)\n"
    "• <code>/nsfw level low|normal|high</code> — sensitivity\n"
    "• <code>/nsfw safe</code> | <code>safepack</code> (reply) — whitelist\n"
    "• <code>/nsfw ban</code> | <code>banpack</code> (reply) — always delete\n"
    "• <code>/nsfw test</code> (reply) — show AI detection scores\n"
    "• <code>/nsfw clear</code> — reset lists\n\n"
    "3 NSFW media in 10 seconds = auto mute (admins can unmute via Rich Panel button)."
)

COMMANDS = [
    ("nsfw", "NSFW media filter settings & controls"),
]

# ----------------------------------------------------------------------------
# STATE
# ----------------------------------------------------------------------------
_sem = asyncio.Semaphore(max(1, WORKERS))
_pending = 0
_stats = {"scanned": 0, "removed": 0, "gray": 0, "restored": 0, "dropped": 0, "errors": 0}

_cache: OrderedDict[str, str] = OrderedDict()
_cfg_cache: dict[int, tuple[float, dict]] = {}
_admin_cache: dict[int, tuple[float, set[int]]] = {}
_pending_actions: OrderedDict[str, dict] = OrderedDict()
_tasks: set[asyncio.Task] = set()
_warned: dict = {}

_detector = None
_det_failed = False
_det_lock = threading.Lock()

_strikes: dict[tuple[int, int], list[float]] = {}
_clf = None
_clf_retry_at = 0.0
_clf_lock = threading.Lock()


# ----------------------------------------------------------------------------
# SMALL HELPERS
# ----------------------------------------------------------------------------
def _later(delay: float, coro_fn, *args):
    async def run():
        await asyncio.sleep(delay)
        try:
            await coro_fn(*args)
        except Exception:
            pass

    t = asyncio.create_task(run())
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


def _warn_once(key, seconds: int = 600) -> bool:
    now = time.time()
    if now - _warned.get(key, 0) < seconds:
        return False
    _warned[key] = now
    return True


def _cache_get(key: str) -> str | None:
    v = _cache.get(key)
    if v is not None:
        _cache.move_to_end(key)
    return v


def _cache_put(key: str, val: str) -> None:
    _cache[key] = val
    _cache.move_to_end(key)
    while len(_cache) > CACHE_CAP:
        _cache.popitem(last=False)


def _user_link(uid: int, name: str | None) -> str:
    return f'<a href="tg://user?id={uid}">{F(html.escape(name or str(uid)))}</a>'


def _new_token(info: dict) -> str:
    token = secrets.token_hex(4)
    info["ts"] = time.time()
    _pending_actions[token] = info
    while len(_pending_actions) > 3000:
        _pending_actions.popitem(last=False)
    return token


async def _cfg(chat_id: int, fresh: bool = False) -> dict:
    now = time.time()
    hit = _cfg_cache.get(chat_id)
    if hit and not fresh and now - hit[0] < 30:
        return hit[1]
    try:
        data = await dbase.cfg_get(chat_id) or {}
    except Exception as e:
        log.warning("cfg_get failed: %s", e)
        data = hit[1] if hit else {}
    _cfg_cache[chat_id] = (now, data)
    return data


async def _cfg_save(chat_id: int, **kw) -> None:
    await dbase.cfg_set(chat_id, **kw)
    hit = _cfg_cache.get(chat_id)
    base = dict(hit[1]) if hit else {}
    base.update(kw)
    _cfg_cache[chat_id] = (time.time(), base)


async def _is_admin(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int, fresh: bool = False) -> bool:
    if user_id in OWNER_IDS:
        return True
    now = time.time()
    hit = _admin_cache.get(chat_id)
    if hit and not fresh and now - hit[0] < 300:
        return user_id in hit[1]
    try:
        admins = await ctx.bot.get_chat_administrators(chat_id)
        ids = {a.user.id for a in admins}
    except TelegramError:
        ids = hit[1] if hit else set()
    _admin_cache[chat_id] = (now, ids)
    return user_id in ids


async def _can_configure(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, user_id: int) -> bool:
    if user_id in OWNER_IDS:
        return True
    try:
        m = await ctx.bot.get_chat_member(chat_id, user_id)
    except TelegramError:
        return False
    if m.status == ChatMemberStatus.OWNER:
        return True
    return m.status == ChatMemberStatus.ADMINISTRATOR and bool(getattr(m, "can_change_info", False))


async def _delete(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, msg_id: int) -> bool:
    try:
        await ctx.bot.delete_message(chat_id, msg_id)
        return True
    except TelegramError as e:
        if _warn_once(("del", chat_id)):
            log.warning("nsfw: cannot delete in %s: %s", chat_id, e)
        return False


def _tokens(desc: dict) -> list[str]:
    t = [f"f:{desc['uid']}"]
    if desc.get("set_name"):
        t.append(f"p:{desc['set_name']}")
    return t


def _add_list(items, new: str) -> list[str]:
    items = [x for x in (items or []) if x != new]
    items.append(new)
    return items[-LIST_CAP:]


# ----------------------------------------------------------------------------
# MEDIA DESCRIPTION
# ----------------------------------------------------------------------------
def _thumb_id(obj):
    th = getattr(obj, "thumbnail", None) or getattr(obj, "thumb", None)
    return getattr(th, "file_id", None)


def _describe(msg) -> dict | None:
    if msg.photo:
        p = msg.photo[-1]
        return dict(
            kind="photo", file_id=p.file_id, uid=p.file_unique_id,
            size=p.file_size, video=False, thumb_id=None, set_name=None,
        )
    st = msg.sticker
    if st:
        if st.is_animated:
            return None
        return dict(
            kind="vsticker" if st.is_video else "sticker", file_id=st.file_id,
            uid=st.file_unique_id, size=st.file_size, video=bool(st.is_video),
            thumb_id=_thumb_id(st), set_name=st.set_name,
        )
    for attr, kind in (("animation", "animation"), ("video", "video"), ("video_note", "video_note")):
        obj = getattr(msg, attr, None)
        if obj:
            return dict(
                kind=kind, file_id=obj.file_id, uid=obj.file_unique_id,
                size=obj.file_size, video=True, thumb_id=_thumb_id(obj), set_name=None,
            )
    doc = msg.document
    if doc:
        mime = (doc.mime_type or "").lower()
        if mime.startswith("image/") and "svg" not in mime:
            return dict(
                kind="document", file_id=doc.file_id, uid=doc.file_unique_id,
                size=doc.file_size, video=False, thumb_id=None, set_name=None,
            )
        if mime.startswith("video/"):
            return dict(
                kind="document", file_id=doc.file_id, uid=doc.file_unique_id,
                size=doc.file_size, video=True, thumb_id=_thumb_id(doc), set_name=None,
            )
    return None


# ----------------------------------------------------------------------------
# DETECTION (pure functions)
# ----------------------------------------------------------------------------
def _thresholds(level: str, sticker: bool) -> dict[str, tuple[float, float]]:
    adj = LEVEL_ADJ.get(level, 0.0) + (STICKER_ADJ if sticker else 0.0)
    out = {}
    for cat, base in BASE_HARD.items():
        hard = min(0.95, base + adj)
        soft = max(0.35, hard - 0.22)
        out[cat] = (hard, soft)
    return out


def _eval_dets(dets, size, thr) -> dict:
    w, h = size
    area = max(1, w * h)
    best, raw = {}, []
    for d in dets or []:
        label = d.get("class") or d.get("label")
        score = float(d.get("score", 0) or 0)
        if score >= 0.25:
            raw.append((label, round(score, 2)))
        cat = LABELS.get(label)
        if not cat:
            continue
        box = d.get("box") or [0, 0, 0, 0]
        if "class" in d:
            bw, bh = box[2], box[3]
        else:
            bw, bh = box[2] - box[0], box[3] - box[1]
        if bw * bh / area < MIN_AREA:
            continue
        best[cat] = max(best.get(cat, 0.0), score)
    level, top = 0, 0.0
    for cat, s in best.items():
        hard, soft = thr[cat]
        if s >= hard:
            level = 2
        elif s >= soft:
            level = max(level, 1)
        top = max(top, s)
    raw.sort(key=lambda x: -x[1])
    return {"level": level, "best": round(top, 3), "cats": best, "raw": raw[:6]}


def _verdict(frames: list[dict], video: bool, thumb_only: bool = False) -> str:
    hits = sum(1 for f in frames if f["level"] == 2)
    soft = any(f["level"] >= 1 for f in frames)
    top = max((f["best"] for f in frames), default=0.0)
    if video:
        need = 2 if len(frames) >= 3 else 1
        if hits >= need or (hits >= 1 and top >= 0.88):
            v = "nsfw"
        elif soft:
            v = "gray"
        else:
            v = "safe"
    else:
        v = "nsfw" if hits else ("gray" if soft else "safe")
    if thumb_only and v == "nsfw" and top < 0.85:
        v = "gray"
    return v


# ----------------------------------------------------------------------------
# MODEL + FILES
# ----------------------------------------------------------------------------
def _load_detector():
    global _detector, _det_failed
    with _det_lock:
        if _detector is not None or _det_failed:
            return _detector
        try:
            from nudenet import NudeDetector
            kw = {}
            if os.getenv("NSFW_MODEL_PATH"):
                kw["model_path"] = os.getenv("NSFW_MODEL_PATH")
            if os.getenv("NSFW_RES"):
                kw["inference_resolution"] = int(os.getenv("NSFW_RES"))
            try:
                _detector = NudeDetector(**kw)
            except TypeError:
                _detector = NudeDetector()
        except Exception as e:
            _det_failed = True
            log.info("nsfw: NudeNet unavailable (optional: pip install nudenet pillow): %s", e)
        return _detector


def model_ready() -> bool:
    try:
        import nudenet  # noqa: F401
        return not _det_failed
    except Exception:
        return False


def _load_clf():
    global _clf, _clf_retry_at
    if not CLF_ENABLED:
        return None
    with _clf_lock:
        if _clf is not None:
            return _clf
        if time.time() < _clf_retry_at:
            return None
        try:
            import onnxruntime as ort
            url, size = CLF_MODELS.get(CLF_MODEL, CLF_MODELS["inception_v3"])
            path = os.path.join(MODEL_DIR, os.path.basename(url))
            if not os.path.exists(path) or os.path.getsize(path) < 1_000_000:
                os.makedirs(MODEL_DIR, exist_ok=True)
                log.info("nsfw: downloading classifier model %s ...", os.path.basename(url))
                tmp = path + ".part"
                with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
                    shutil.copyfileobj(r, f)
                os.replace(tmp, path)
            sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
            _clf = (sess, sess.get_inputs()[0].name, sess.get_outputs()[0].name, size)
            log.info("nsfw: classifier ready (%s)", os.path.basename(path))
        except Exception as e:
            _clf_retry_at = time.time() + 600
            log.info("nsfw: classifier unavailable (retry in 10 min): %s", e)
        return _clf


def clf_state() -> str:
    if not CLF_ENABLED:
        return "off"
    return "ready" if _clf is not None else "loading/unavailable"


def _classify_file(path: str):
    c = _load_clf()
    if not c:
        return None
    try:
        import numpy as np
        from PIL import Image
        sess, inp, out, size = c
        with Image.open(path) as im:
            im = im.convert("RGB").resize((size, size), Image.NEAREST)
        x = (np.asarray(im, dtype=np.float32) / 255.0)[None, ...]
        probs = np.asarray(sess.run([out], {inp: x})[0][0], dtype=np.float64)
        tot = float(probs.sum())
        if not 0.98 <= tot <= 1.02:
            e = np.exp(probs - probs.max())
            probs = e / e.sum()
        return {k: float(v) for k, v in zip(CLF_LABELS, probs)}
    except Exception as e:
        if _warn_once("clf_err", 300):
            log.warning("nsfw: classify failed: %s", e)
        return None


def _clf_thresholds(level: str, sticker: bool) -> tuple[float, float]:
    adj = LEVEL_ADJ.get(level, 0.0) + (STICKER_ADJ if sticker else 0.0)
    hard = min(0.97, CLF_HARD + adj)
    soft = max(0.40, min(hard - 0.10, CLF_SOFT + adj))
    return hard, soft


def _merge_clf(res: dict, clf: dict | None, thr: tuple[float, float]) -> dict:
    if not clf:
        return res
    hard, soft = thr
    explicit = clf["porn"] + clf["hentai"]
    res["clf"] = clf
    res["explicit"] = round(explicit, 3)
    lvl = res["level"]
    if explicit >= hard:
        lvl = 2
    elif explicit >= soft:
        lvl = max(lvl, 1)
    if res["level"] >= 1 and explicit >= soft - 0.15:
        lvl = 2
    res["level"] = lvl
    res["best"] = round(max(res["best"], explicit), 3)
    return res


def _detect_file(path: str):
    det = _load_detector()
    if det is None:
        raise RuntimeError("NudeNet not available")
    from PIL import Image
    with Image.open(path) as im:
        size = im.size
    return det.detect(path), size


def _analyze_file(path: str):
    dets, size = _detect_file(path)
    return dets, size, _classify_file(path)


def _prep_image(src: str, dst: str) -> bool:
    try:
        from PIL import Image
        with Image.open(src) as im:
            try:
                im.seek(0)
            except Exception:
                pass
            im = im.convert("RGBA")
            bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
            bg.alpha_composite(im)
            rgb = bg.convert("RGB")
            if max(rgb.size) > 1280:
                rgb.thumbnail((1280, 1280))
            rgb.save(dst, "JPEG", quality=92)
        return True
    except Exception as e:
        log.warning("nsfw: image prep failed: %s", e)
        return False


async def _run(*args, timeout: int = 25):
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
    except (FileNotFoundError, OSError):
        return None
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        return out
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return None


async def _extract_frames(src: str, outdir: str) -> list[str]:
    if not shutil.which("ffmpeg"):
        return []
    dur = 0.0
    if shutil.which("ffprobe"):
        out = await _run(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "csv=p=0", src, timeout=15,
        )
        try:
            dur = float((out or b"0").decode().strip().splitlines()[0])
        except Exception:
            dur = 0.0
    n = max(1, VIDEO_FRAMES)
    times = [dur * (i + 0.5) / n for i in range(n)] if dur > 0 else [0.0, 0.5, 1.0][:n]
    frames = []
    for i, t in enumerate(times):
        dst = os.path.join(outdir, f"f{i}.jpg")
        await _run(
            "ffmpeg", "-v", "error", "-ss", f"{t:.2f}", "-i", src, "-frames:v", "1",
            "-vf", "scale='min(640,iw)':-2", "-y", dst, timeout=25,
        )
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            frames.append(dst)
    return frames


async def _download(ctx: ContextTypes.DEFAULT_TYPE, file_id: str, dst: str) -> None:
    f = await ctx.bot.get_file(file_id)
    await f.download_to_drive(custom_path=dst)


async def _scan(ctx: ContextTypes.DEFAULT_TYPE, desc: dict, level: str) -> dict:
    global _pending
    if _pending >= MAX_QUEUE:
        _stats["dropped"] += 1
        return {"verdict": "skip", "frames": []}
    _pending += 1
    try:
        async with _sem:
            sticker = desc["kind"] in ("sticker", "vsticker")
            thr = _thresholds(level, sticker)
            cthr = _clf_thresholds(level, sticker)
            with tempfile.TemporaryDirectory(prefix="nsfw_") as td:
                paths, thumb_only = [], False
                src = os.path.join(td, "src")
                ok = False
                if not (desc.get("size") and desc["size"] > MAX_BYTES):
                    try:
                        await _download(ctx, desc["file_id"], src)
                        ok = True
                    except Exception as e:
                        log.warning("nsfw: download failed: %s", e)
                if ok and desc["video"]:
                    paths = await _extract_frames(src, td)
                elif ok:
                    dst = os.path.join(td, "img.jpg")
                    if await asyncio.to_thread(_prep_image, src, dst):
                        paths = [dst]
                if not paths and desc.get("thumb_id"):
                    try:
                        tsrc = os.path.join(td, "thumb")
                        await _download(ctx, desc["thumb_id"], tsrc)
                        tdst = os.path.join(td, "thumb.jpg")
                        if await asyncio.to_thread(_prep_image, tsrc, tdst):
                            paths, thumb_only = [tdst], True
                    except Exception as e:
                        log.warning("nsfw: thumbnail failed: %s", e)
                if not paths:
                    return {"verdict": "skip", "frames": []}
                frames = []
                for p in paths:
                    dets, size, clf = await asyncio.to_thread(_analyze_file, p)
                    frames.append(_merge_clf(_eval_dets(dets, size, thr), clf, cthr))
                _stats["scanned"] += 1
                return {
                    "verdict": _verdict(frames, desc["video"], thumb_only),
                    "frames": frames,
                    "thumb_only": thumb_only,
                    "thr": thr,
                    "cthr": cthr,
                }
    except Exception as e:
        _stats["errors"] += 1
        if _warn_once("scan_err", 300):
            log.warning("nsfw: scan error: %s", e)
        return {"verdict": "error", "frames": [], "err": str(e)}
    finally:
        _pending -= 1


# ----------------------------------------------------------------------------
# ACTIONS (Rich Panel powered)
# ----------------------------------------------------------------------------
async def _send_notice(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    header: str,
    body: str,
    buttons: list[rp.ButtonRow] | None,
    ttl: int,
    reply_to: int | None = None,
    fallback_emoji: str = "🔞",
):
    panel = rp.quick_panel(header, body, buttons=buttons, fallback_emoji=fallback_emoji)
    try:
        m = await rp.send_panel(ctx, chat_id, panel, reply_to=reply_to)
    except TelegramError as e:
        log.warning("nsfw: notice failed: %s", e)
        return None
    if ttl and hasattr(m, "message_id"):
        _later(ttl, ctx.bot.delete_message, chat_id, m.message_id)
    return m


def _locked_perms() -> ChatPermissions:
    base = dict(
        can_send_messages=False, can_send_polls=False, can_send_other_messages=False,
        can_add_web_page_previews=False, can_change_info=False, can_invite_users=False,
        can_pin_messages=False,
    )
    extra = dict(
        can_send_audios=False, can_send_documents=False, can_send_photos=False,
        can_send_videos=False, can_send_video_notes=False, can_send_voice_notes=False,
    )
    try:
        return ChatPermissions(**base, **extra)
    except TypeError:
        return ChatPermissions(**base)


async def _open_perms(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> ChatPermissions:
    try:
        chat = await ctx.bot.get_chat(chat_id)
        if chat.permissions:
            return chat.permissions
    except TelegramError:
        pass
    try:
        return ChatPermissions.all_permissions()
    except AttributeError:
        return ChatPermissions(
            can_send_messages=True, can_send_polls=True,
            can_send_other_messages=True, can_add_web_page_previews=True,
        )


def _strike(chat_id: int, user_id: int) -> int:
    now = time.time()
    key = (chat_id, user_id)
    hits = [t for t in _strikes.get(key, []) if now - t <= MUTE_WINDOW] + [now]
    _strikes[key] = hits
    if len(_strikes) > 5000:
        for k in [k for k, v in _strikes.items() if not v or now - v[-1] > MUTE_WINDOW]:
            _strikes.pop(k, None)
    return len(hits)


async def _mute_user(ctx: ContextTypes.DEFAULT_TYPE, chat, user) -> bool:
    until = None
    if MUTE_SECONDS > 0:
        until = datetime.now(timezone.utc) + timedelta(seconds=MUTE_SECONDS)
    try:
        await ctx.bot.restrict_chat_member(chat.id, user.id, permissions=_locked_perms(), until_date=until)
    except TelegramError as e:
        if _warn_once(("mute", chat.id)):
            log.warning("nsfw: cannot mute in %s: %s", chat.id, e)
        return False
    token = _new_token({"chat": chat.id, "kind": "mute", "user": user.id, "user_name": user.first_name})
    buttons = [rp.row(rp.btn("Unmute", f"nsfw:um:{token}", style="primary", icon=UNMUTE_ICON))]
    await _send_notice(
        ctx,
        chat.id,
        "NSFW Auto-Mute",
        f"{_user_link(user.id, user.first_name)} was muted for sending NSFW media repeatedly.",
        buttons,
        0,
        fallback_emoji="🔇",
    )
    return True


VALID_NSFW_ACTIONS = ("none", "warn", "mute", "ban")


def _nsfw_action_settings(cfg: dict) -> tuple[bool, str]:
    """Return (delete_enabled, penalty_action) for NSFW Guard."""
    do_delete = bool(cfg.get("nsfw_delete", True))
    act = cfg.get("nsfw_action", "none")
    if act not in VALID_NSFW_ACTIONS:
        act = "none"
    return do_delete, act


async def _remove(ctx: ContextTypes.DEFAULT_TYPE, chat, msg, desc: dict, user, cfg: dict | None = None) -> None:
    cfg = cfg if cfg is not None else (await _cfg(chat.id) or {})
    do_delete, act = _nsfw_action_settings(cfg)
    deleted = False
    if do_delete:
        deleted = await _delete(ctx, chat.id, msg.message_id)
        if not deleted and _warn_once(("nodel", chat.id)):
            await _send_notice(
                ctx,
                chat.id,
                "Missing Permission",
                "NSFW media found but I cannot delete it. Give me the Delete Messages right.",
                None,
                60,
                fallback_emoji="⚠️",
            )
        if deleted:
            _stats["removed"] += 1

    if act == "warn":
        warn_limit = int(cfg.get("warn_limit", 3))
        count = await dbase.warn_add(chat.id, user.id, reason="NSFW media")
        if count >= warn_limit:
            await dbase.warn_reset(chat.id, user.id)
            act = "mute"
        else:
            del_note = " Message removed." if deleted else ""
            await _send_notice(
                ctx,
                chat.id,
                "NSFW Warning Issued",
                f"{_user_link(user.id, user.first_name)} received warning <b>{count}/{warn_limit}</b> for NSFW media.{del_note}",
                None,
                NOTICE_TTL,
                fallback_emoji="⚠️",
            )
            return

    if act == "mute":
        if await _mute_user(ctx, chat, user):
            return

    if act == "ban":
        try:
            await ctx.bot.ban_chat_member(chat.id, user.id)
            token = _new_token({"chat": chat.id, "kind": "ban", "user": user.id, "user_name": user.first_name})
            buttons = [rp.row(rp.btn("Unban", f"nsfw:ub:{token}", style="success"))]
            del_note = " Message removed." if deleted else ""
            await _send_notice(
                ctx,
                chat.id,
                "NSFW Auto-Ban",
                f"{_user_link(user.id, user.first_name)} was banned for sending NSFW media.{del_note}",
                buttons,
                0,
                fallback_emoji="🔨",
            )
            return
        except TelegramError as e:
            if _warn_once(("ban", chat.id)):
                log.warning("nsfw: cannot ban in %s: %s", chat.id, e)

    if not deleted:
        await _gray_alert(ctx, chat, msg, desc, user)
        return

    if _strike(chat.id, user.id) >= MUTE_STRIKES:
        _strikes.pop((chat.id, user.id), None)
        if await _mute_user(ctx, chat, user):
            return
    token = _new_token({
        "chat": chat.id, "desc": desc, "msg_id": msg.message_id,
        "sender": user.id, "sender_name": user.first_name,
    })
    buttons = [rp.row(rp.btn("Not NSFW (Restore)", f"nsfw:ok:{token}", style="success"))]
    await _send_notice(
        ctx,
        chat.id,
        "NSFW Media Removed",
        f"{_user_link(user.id, user.first_name)} sent explicit media. Message removed.",
        buttons,
        NOTICE_TTL,
        fallback_emoji="🔞",
    )


async def _gray_alert(ctx: ContextTypes.DEFAULT_TYPE, chat, msg, desc: dict, user) -> None:
    _stats["gray"] += 1
    token = _new_token({
        "chat": chat.id, "desc": desc, "msg_id": msg.message_id,
        "sender": user.id, "sender_name": user.first_name,
    })
    buttons = [
        rp.row(
            rp.btn("🗑 Delete", f"nsfw:del:{token}", style="danger"),
            rp.btn("✅ Safe", f"nsfw:safe:{token}", style="success"),
        )
    ]
    await _send_notice(
        ctx,
        chat.id,
        "NSFW Review Needed",
        "This media might be NSFW. Admins, please verify.",
        buttons,
        ALERT_TTL,
        reply_to=msg.message_id,
        fallback_emoji="⚠️",
    )


# ----------------------------------------------------------------------------
# MAIN MEDIA HANDLER
# ----------------------------------------------------------------------------
async def on_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or chat.type == ChatType.PRIVATE:
        return
    if user.is_bot or is_anon_admin(update) or msg.sender_chat:
        return

    cfg = await _cfg(chat.id)
    if not cfg.get("nsfw_on"):
        return
    desc = _describe(msg)
    if not desc:
        return
    if await _is_admin(ctx, chat.id, user.id):
        return

    tokens = _tokens(desc)
    wl = set(cfg.get("nsfw_wl") or [])
    if wl.intersection(tokens):
        return
    level = cfg.get("nsfw_level") or "normal"
    bl = set(cfg.get("nsfw_bl") or [])
    if bl.intersection(tokens):
        await _remove(ctx, chat, msg, desc, user, cfg)
        return

    key = f"{desc['uid']}:{level}"
    cached = _cache_get(key)
    fresh = cached is None
    if fresh:
        res = await _scan(ctx, desc, level)
        verdict = res["verdict"]
        if verdict in ("skip", "error"):
            return
        _cache_put(key, verdict)
    else:
        verdict = cached

    if verdict == "nsfw" or (verdict == "gray" and AUTO_DELETE_GRAY):
        await _remove(ctx, chat, msg, desc, user, cfg)
    elif verdict == "gray" and fresh:
        await _gray_alert(ctx, chat, msg, desc, user)


# ----------------------------------------------------------------------------
# RICH PANEL STATUS & CALLBACKS
# ----------------------------------------------------------------------------
def _nsfw_status_panel(chat_id: int, cfg: dict) -> rp.RichPanel:
    on = bool(cfg.get("nsfw_on"))
    lvl = cfg.get("nsfw_level") or "normal"
    do_delete, act = _nsfw_action_settings(cfg)
    status_str = "ON ✅" if on else "OFF ❌"
    body = (
        f"Status: <b>{status_str}</b> • Level: <b>{lvl}</b>\n"
        f"Delete Media: <b>{'🟢 ON' if do_delete else '🔴 OFF'}</b> • Action: <b>{act.upper()}</b>\n"
        f"Safe List: <b>{len(cfg.get('nsfw_wl') or [])}</b> • Ban List: <b>{len(cfg.get('nsfw_bl') or [])}</b>\n"
        f"Model: <b>{'ready ✅' if model_ready() else 'not installed ❌'}</b> • "
        f"Classifier: <b>{clf_state()}</b>\n"
        f"FFmpeg: <b>{'yes ✅' if shutil.which('ffmpeg') else 'no ❌ (thumbnail only)'}</b>\n"
        f"Stats: scanned {_stats['scanned']} • removed {_stats['removed']} • alerts {_stats['gray']} • restored {_stats['restored']}"
    )
    toggle_label = "Disable NSFW" if on else "Enable NSFW"
    toggle_style = "danger" if on else "success"
    del_label = "Delete: ON" if do_delete else "Delete: OFF"
    del_style = "success" if do_delete else "danger"
    return rp.RichPanel(
        blocks=[
            rp.quote("NSFW Guard Control", emoji_id=config.HELP_EMOJI_IDS[1], fallback="🔞"),
            rp.para(body),
            rp.divider(),
            rp.row(
                rp.btn(toggle_label, f"nsfw:toggle:{chat_id}", style=toggle_style, icon=ON_ICON),
                rp.btn(del_label, f"nsfw:deltog:{chat_id}", style=del_style),
            ),
            rp.row(
                rp.btn("Low", f"nsfw:lvl:{chat_id}:low", style="success" if lvl == "low" else "primary"),
                rp.btn("Normal", f"nsfw:lvl:{chat_id}:normal", style="success" if lvl == "normal" else "primary"),
                rp.btn("High", f"nsfw:lvl:{chat_id}:high", style="success" if lvl == "high" else "primary"),
            ),
            rp.row(
                rp.btn("None", f"nsfw:act:{chat_id}:none", style="success" if act == "none" else "primary"),
                rp.btn("Warn", f"nsfw:act:{chat_id}:warn", style="success" if act == "warn" else "primary"),
            ),
            rp.row(
                rp.btn("Mute", f"nsfw:act:{chat_id}:mute", style="success" if act == "mute" else "primary"),
                rp.btn("Ban", f"nsfw:act:{chat_id}:ban", style="success" if act == "ban" else "primary"),
            ),
            rp.row(rp.btn("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)),
        ]
    )


async def _repost(ctx: ContextTypes.DEFAULT_TYPE, info: dict) -> None:
    d = info["desc"]
    who = _user_link(info["sender"], info.get("sender_name"))
    cap = T(f"✅ Restored — sent by {who}")
    chat = info["chat"]
    kind, fid = d["kind"], d["file_id"]
    if kind == "photo":
        await ctx.bot.send_photo(chat, fid, caption=cap, parse_mode="HTML")
    elif kind == "animation":
        await ctx.bot.send_animation(chat, fid, caption=cap, parse_mode="HTML")
    elif kind == "video":
        await ctx.bot.send_video(chat, fid, caption=cap, parse_mode="HTML")
    elif kind == "document":
        await ctx.bot.send_document(chat, fid, caption=cap, parse_mode="HTML")
    elif kind in ("sticker", "vsticker"):
        await ctx.bot.send_message(chat, cap, parse_mode="HTML")
        await ctx.bot.send_sticker(chat, fid)
    elif kind == "video_note":
        await ctx.bot.send_message(chat, cap, parse_mode="HTML")
        await ctx.bot.send_video_note(chat, fid)


async def nsfw_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    parts = qy.data.split(":")
    if len(parts) < 3:
        await qy.answer()
        return

    action = parts[1]

    # Interactive control panel callbacks
    if action == "toggle":
        chat_id = int(parts[2])
        if not await _can_configure(ctx, chat_id, qy.from_user.id):
            await qy.answer("You need Change Info admin permission.", show_alert=True)
            return
        cfg = await _cfg(chat_id, fresh=True)
        new_state = not bool(cfg.get("nsfw_on"))
        if new_state and not model_ready():
            await qy.answer("NudeNet not installed on server (pip install nudenet pillow).", show_alert=True)
            return
        await _cfg_save(chat_id, nsfw_on=new_state)
        cfg["nsfw_on"] = new_state
        await rp.edit_panel(qy, _nsfw_status_panel(chat_id, cfg))
        await qy.answer(f"NSFW Guard {'ON' if new_state else 'OFF'}")
        return

    if action == "deltog":
        chat_id = int(parts[2])
        if not await _can_configure(ctx, chat_id, qy.from_user.id):
            await qy.answer("You need Change Info admin permission.", show_alert=True)
            return
        cfg = await _cfg(chat_id, fresh=True)
        do_del, _ = _nsfw_action_settings(cfg)
        new_del = not do_del
        await _cfg_save(chat_id, nsfw_delete=new_del)
        cfg["nsfw_delete"] = new_del
        await rp.edit_panel(qy, _nsfw_status_panel(chat_id, cfg))
        await qy.answer(f"NSFW Delete {'ON' if new_del else 'OFF'}")
        return

    if action == "act" and len(parts) == 4:
        chat_id = int(parts[2])
        act = parts[3]
        if act not in VALID_NSFW_ACTIONS:
            await qy.answer()
            return
        if not await _can_configure(ctx, chat_id, qy.from_user.id):
            await qy.answer("You need Change Info admin permission.", show_alert=True)
            return
        await _cfg_save(chat_id, nsfw_action=act)
        cfg = await _cfg(chat_id, fresh=True)
        await rp.edit_panel(qy, _nsfw_status_panel(chat_id, cfg))
        await qy.answer(f"NSFW Action set to {act.upper()}")
        return

    if action == "lvl" and len(parts) == 4:
        chat_id = int(parts[2])
        lvl = parts[3]
        if lvl not in LEVEL_ADJ:
            await qy.answer()
            return
        if not await _can_configure(ctx, chat_id, qy.from_user.id):
            await qy.answer("You need Change Info admin permission.", show_alert=True)
            return
        await _cfg_save(chat_id, nsfw_level=lvl)
        cfg = await _cfg(chat_id, fresh=True)
        await rp.edit_panel(qy, _nsfw_status_panel(chat_id, cfg))
        await qy.answer(f"Sensitivity set to {lvl}")
        return

    # Pending action token callbacks
    token = parts[2]
    info = _pending_actions.get(token)
    if not info:
        await qy.answer("This button has expired.", show_alert=True)
        return
    chat_id = info["chat"]
    if not await _is_admin(ctx, chat_id, qy.from_user.id, fresh=True):
        await qy.answer("Only admins can use this.", show_alert=True)
        return

    if action == "um":
        try:
            await ctx.bot.restrict_chat_member(chat_id, info["user"], permissions=await _open_perms(ctx, chat_id))
        except TelegramError as e:
            await qy.answer(f"Could not unmute: {e}", show_alert=True)
            return
        _pending_actions.pop(token, None)
        await qy.answer("Unmuted.")
        panel = rp.quick_panel(
            "User Unmuted",
            f"{_user_link(info['user'], info.get('user_name'))} was unmuted by {_user_link(qy.from_user.id, qy.from_user.first_name)}.",
            fallback_emoji="🔊",
        )
        await rp.edit_panel(qy, panel)
        return

    if action == "ub":
        try:
            await ctx.bot.unban_chat_member(chat_id, info["user"])
        except TelegramError as e:
            await qy.answer(f"Could not unban: {e}", show_alert=True)
            return
        _pending_actions.pop(token, None)
        await qy.answer("Unbanned.")
        panel = rp.quick_panel(
            "User Unbanned",
            f"{_user_link(info['user'], info.get('user_name'))} was unbanned by {_user_link(qy.from_user.id, qy.from_user.first_name)}.",
            fallback_emoji="🔓",
        )
        await rp.edit_panel(qy, panel)
        return

    cfg = await _cfg(chat_id, fresh=True)
    d = info["desc"]

    if action in ("ok", "safe"):
        await _cfg_save(
            chat_id,
            nsfw_wl=_add_list(cfg.get("nsfw_wl"), f"f:{d['uid']}"),
            nsfw_bl=[x for x in (cfg.get("nsfw_bl") or []) if x != f"f:{d['uid']}"],
        )
        for lvl in LEVEL_ADJ:
            _cache_put(f"{d['uid']}:{lvl}", "safe")
        if action == "ok":
            try:
                await _repost(ctx, info)
            except TelegramError as e:
                log.warning("nsfw: repost failed: %s", e)
            _stats["restored"] += 1
        await qy.answer("Marked as safe.")
    elif action == "del":
        await _cfg_save(chat_id, nsfw_bl=_add_list(cfg.get("nsfw_bl"), f"f:{d['uid']}"))
        if info.get("msg_id"):
            await _delete(ctx, chat_id, info["msg_id"])
        _stats["removed"] += 1
        await qy.answer("Deleted.")
    else:
        await qy.answer()
        return

    _pending_actions.pop(token, None)
    try:
        await qy.message.delete()
    except TelegramError:
        pass


# ----------------------------------------------------------------------------
# /nsfw COMMAND
# ----------------------------------------------------------------------------
def _fmt_test(res: dict, level: str, desc: dict) -> str:
    thr = res.get("thr") or _thresholds(level, desc["kind"] in ("sticker", "vsticker"))
    v = res["verdict"]
    icon = {"safe": "✅", "gray": "⚠️", "nsfw": "🔞"}.get(v, "❔")
    lines = [f"<b>🔬 NSFW test</b> — {icon} <b>{v}</b>"]
    if res.get("thumb_only"):
        lines.append("<i>only the thumbnail was checked</i>")
    lines.append(f"level: {level} • type: {desc['kind']}")
    lines.append("delete / alert from: " + ", ".join(f"{c} {h:.2f}/{s:.2f}" for c, (h, s) in thr.items()))
    if res.get("cthr"):
        lines.append(f"ai delete / alert from (porn+hentai): {res['cthr'][0]:.2f} / {res['cthr'][1]:.2f}")
    elif CLF_ENABLED:
        lines.append("<i>ai classifier not loaded yet — NudeNet only</i>")
    for i, f in enumerate(res.get("frames", []), 1):
        cats = ", ".join(f"{c} {s:.2f}" for c, s in sorted(f["cats"].items(), key=lambda x: -x[1])) or "no explicit part"
        ai = ""
        if f.get("clf"):
            c = f["clf"]
            ai = f" | ai: porn {c['porn']:.2f}, hentai {c['hentai']:.2f}, sexy {c['sexy']:.2f}, drawings {c['drawings']:.2f}"
        lines.append(f"frame {i}: <b>{['safe', 'alert', 'delete'][f['level']]}</b> — {cats}{ai}")
    return "\n".join(lines)


async def nsfw_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type == ChatType.PRIVATE:
        await say(ctx, chat.id, T("<blockquote>Use this command in a group.</blockquote>"), reply_to=msg.message_id)
        return
    args = [a.lower() for a in (ctx.args or [])]
    cfg = await _cfg(chat.id, fresh=True)

    async def reply(text: str):
        await say(ctx, chat.id, T(f"<blockquote>{text}</blockquote>"), reply_to=msg.message_id)

    if not args:
        if not await _is_admin(ctx, chat.id, user.id):
            await reply("Only admins can use this.")
            return
        await rp.send_panel(ctx, chat.id, _nsfw_status_panel(chat.id, cfg), reply_to=msg.message_id)
        return

    cmd = args[0]

    if cmd in ("on", "off", "level", "clear", "delete", "del", "mode", "action"):
        if not await _can_configure(ctx, chat.id, user.id):
            await reply("You need the Change Info admin right for this.")
            return
        if cmd == "on":
            if not model_ready():
                await reply("The detection model is not installed on the server. Run <code>pip install nudenet pillow</code>")
                return
            warn = ""
            try:
                me = await ctx.bot.get_chat_member(chat.id, ctx.bot.id)
                if me.status != ChatMemberStatus.OWNER and not getattr(me, "can_delete_messages", False):
                    warn = "\n⚠️ Give me the <b>Delete Messages</b> right or I cannot remove anything."
            except TelegramError:
                pass
            await _cfg_save(chat.id, nsfw_on=True)
            await reply(f"{pe(ON_ICON, '✅')} NSFW Guard is now <b>ON</b>{warn}")
        elif cmd == "off":
            await _cfg_save(chat.id, nsfw_on=False)
            await reply("NSFW Guard is now <b>OFF ❌</b>")
        elif cmd == "clear":
            await _cfg_save(chat.id, nsfw_wl=[], nsfw_bl=[])
            await reply("Safe list and ban list cleared ✅")
        elif cmd in ("delete", "del"):
            val = args[1] if len(args) > 1 else ""
            if val not in ("on", "off", "yes", "no"):
                await reply("Usage: <code>/nsfw delete on|off</code>")
                return
            on = val in ("on", "yes")
            await _cfg_save(chat.id, nsfw_delete=on)
            await reply(f"NSFW Delete Media turned <b>{'ON ✅' if on else 'OFF ❌'}</b>")
        elif cmd in ("mode", "action"):
            act = args[1] if len(args) > 1 else ""
            if act == "delete":
                await _cfg_save(chat.id, nsfw_delete=True, nsfw_action="none")
                await reply("NSFW mode set to <b>DELETE ON + NONE</b> ✅")
                return
            if act not in VALID_NSFW_ACTIONS:
                await reply("Usage: <code>/nsfw mode none|warn|mute|ban</code> (and <code>/nsfw delete on|off</code>)")
                return
            await _cfg_save(chat.id, nsfw_action=act)
            await reply(f"NSFW penalty action set to <b>{act.upper()}</b> ✅")
        else:
            lvl = args[1] if len(args) > 1 else ""
            if lvl not in LEVEL_ADJ:
                await reply("Usage: <code>/nsfw level low|normal|high</code>\nlow = fewer deletes, high = stricter.")
                return
            await _cfg_save(chat.id, nsfw_level=lvl)
            await reply(f"Sensitivity set to <b>{lvl}</b> ✅")
        return

    if cmd in ("safe", "safepack", "ban", "banpack", "test"):
        if not await _is_admin(ctx, chat.id, user.id, fresh=True):
            await reply("Only admins can use this.")
            return
        target = msg.reply_to_message
        desc = _describe(target) if target else None
        if not desc:
            await reply("Reply to a photo, sticker, GIF or video.")
            return
        pack = cmd.endswith("pack")
        if pack and not desc.get("set_name"):
            await reply("This is not a sticker from a pack.")
            return
        token = f"p:{desc['set_name']}" if pack else f"f:{desc['uid']}"

        if cmd in ("safe", "safepack"):
            bl = [x for x in (cfg.get("nsfw_bl") or []) if x != token]
            await _cfg_save(chat.id, nsfw_wl=_add_list(cfg.get("nsfw_wl"), token), nsfw_bl=bl)
            for lvl in LEVEL_ADJ:
                _cache_put(f"{desc['uid']}:{lvl}", "safe")
            await reply("Marked as safe ✅ It will not be scanned again.")
        elif cmd in ("ban", "banpack"):
            wl = [x for x in (cfg.get("nsfw_wl") or []) if x != token]
            await _cfg_save(chat.id, nsfw_bl=_add_list(cfg.get("nsfw_bl"), token), nsfw_wl=wl)
            await _delete(ctx, chat.id, target.message_id)
            await reply("Blocked ✅ It will be deleted every time.")
        else:
            level = cfg.get("nsfw_level") or "normal"
            if not model_ready():
                await reply("The detection model is not installed on the server.")
                return
            res = await _scan(ctx, desc, level)
            if res["verdict"] in ("skip", "error"):
                await reply("Could not scan this media. Try again later.")
                return
            await reply(_fmt_test(res, level, desc))
        return

    await reply("Unknown option. See <code>/help</code> for NSFW Guard commands.")


# ----------------------------------------------------------------------------
# REGISTER
# ----------------------------------------------------------------------------
def _warmup():
    try:
        _load_detector()
        _load_clf()
    except Exception as e:
        log.debug("nsfw: warmup skipped: %s", e)


def register(app):
    threading.Thread(target=_warmup, daemon=True, name="nsfw-warmup").start()
    media = (
        filters.PHOTO | filters.Sticker.ALL | filters.ANIMATION | filters.VIDEO
        | filters.VIDEO_NOTE | filters.Document.IMAGE | filters.Document.VIDEO
    ) & filters.ChatType.GROUPS
    app.add_handler(MessageHandler(media, on_media), group=NSFW_GROUP)
    app.add_handler(CallbackQueryHandler(nsfw_cb, pattern=r"^nsfw:"))
    dual_command(app, "nsfw", nsfw_cmd, group_only=True, anon_verify=True)
