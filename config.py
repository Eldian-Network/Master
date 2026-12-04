"""Central configuration for the Group Defender Bot (PTB + Local MongoDB)."""
from __future__ import annotations

import os
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MODELS_DIR = BASE_DIR / "models"


def _int_set(env_name: str, default_ids: tuple[int, ...] = ()) -> set[int]:
    raw = os.getenv(env_name, "")
    ids = set(default_ids)
    for part in raw.replace(",", " ").split():
        part = part.strip()
        if part.lstrip("-").isdigit():
            ids.add(int(part))
    return ids


def _int_env(env_name: str, default: int = 0) -> int:
    raw = os.getenv(env_name, "").strip()
    if raw and raw.lstrip("-").isdigit():
        return int(raw)
    return default


# ───────────────────────── BOT CREDENTIALS ─────────────────────────
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
BOT_NAME: str = os.getenv("BOT_NAME", "Nobara Kugisaki").strip()
BOT_VERSION: str = os.getenv("BOT_VERSION", "3.0.0-PTB").strip()

# ───────────────────────── LOCAL MONGODB ─────────────────────────
MONGO_URI: str = (os.getenv("MONGODB_URI") or os.getenv("MONGO_URI") or "mongodb://localhost:27017").strip()
MONGO_DB: str = os.getenv("MONGO_DB", "group_defender_bot").strip()
OLD_NOBARA_DB: str = os.getenv("OLD_NOBARA_DB", "Nobara").strip()
AUTO_MIGRATE_NOBARA: bool = os.getenv("AUTO_MIGRATE_NOBARA", "1") != "0"
AUTO_RESTORE_LEGACY: bool = os.getenv("DISABLE_LEGACY_RESTORE", "0") != "1"
# Compatibility aliases for ported modules
MONGODB_URI: str = MONGO_URI
DATABASE_NAME: str = MONGO_DB

# ───────────────────────── ROLES & IDS ─────────────────────────
BOT_OWNER_ID: int = _int_env("BOT_OWNER_ID", 8373739674)
OWNER_ID: int = BOT_OWNER_ID
OWNERS: set[int] = _int_set("OWNERS", (BOT_OWNER_ID, 7392339658))
DEVS: set[int] = _int_set("DEVS", (BOT_OWNER_ID, 7392339658))
ADMIN_USERS: set[int] = _int_set("ADMIN_USERS", tuple(OWNERS | DEVS))
SUGGESTIONS_CHANNEL: str = os.getenv("SUGGESTIONS_CHANNEL", "-1002401148544").strip()

# ───────────────────────── API KEYS & EXTERNAL INTEGRATIONS ─────────────────────────
API_ID: int = _int_env("API_ID", 0)
API_HASH: str = os.getenv("API_HASH", "").strip()
SESSION_STRING: str = os.getenv("SESSION_STRING", "").strip()
STRING2: str = os.getenv("STRING2", "").strip()
API_KEY: str = os.getenv("API_KEY", "").strip()
ARQ_API_KEY: str = os.getenv("ARQ_API_KEY", "").strip()
OPENAI_KEY: str = os.getenv("OPENAI_KEY", "").strip()
MOVIE_API_KEY: str = os.getenv("MOVIE_API_KEY", "").strip()
LYRICS_GENIUS_TOKEN: str = os.getenv("LYRICS_GENIUS_TOKEN", "").strip()
APIFY_TOKEN: str = os.getenv("APIFY_TOKEN", "").strip()
SPOTIFY_CLIENT_ID: str = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET: str = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
_DEFAULT_ONEGRAB_KEYS: tuple[str, ...] = (
    "2849b9_kn2ADT-qtUZxwDQntG8G8Wsj34iIHrPB",
    "c0453f_cg5LLDWCqz7u1fzs1xcWJb1CXQFVFPMd",
    "475899_iBpKaj2pJV4DGxzIeL-dyIcZKXE8h3s4",
    "39305e_meu1Z7rX-5iz5MDCV82wCElMaZPxm2e5",
    "9375e6_1tfJJe_MO-n-RhjE6jQunM5lV75xKzLB",
    "46a4d9_Id5G6eNp1XCelX-O7Hz3cb5oSbXlBiMO",
)
_raw_onegrab = os.getenv("ONEGRAB_API_KEYS", "").strip()
ONEGRAB_API_KEYS: list[str] = (
    [k.strip() for k in _raw_onegrab.replace(",", " ").split() if k.strip()]
    if _raw_onegrab
    else list(_DEFAULT_ONEGRAB_KEYS)
)

# ───────────────────────── MEDIA / UPLOADER / EFFECTS ─────────────────────────
PRIVATE_MESSAGE_EFFECT_ID: str = os.getenv("PRIVATE_MESSAGE_EFFECT_ID", "5159385139981059251").strip()
START_IMG_URL: str = os.getenv("START_IMG_URL", "https://files.catbox.moe/5zsvmu.jpg").strip()
ALIVE_IMG_URL: str = os.getenv("ALIVE_IMG_URL", "https://files.catbox.moe/wte8ko.jpg").strip()
WAIFU_API_BASE_URL: str = os.getenv("WAIFU_API_BASE_URL", "https://api.waifu.pics").strip()
PASTEBIN_API: str = os.getenv("PASTEBIN_API", "").strip()
IMGBB_API_KEY: str = os.getenv("IMGBB_API_KEY", "").strip()
GLOBAL_USER_AGENT: str = os.getenv(
    "GLOBAL_USER_AGENT",
    "Mozilla/5.0 (compatible; NobaraDefenderBot/3.0; +https://github.com/Eldian-Network/Nobara)",
).strip()

# ───────────────────────── BACKUP / LOG CHANNEL ─────────────────────────
LOG_CHANNEL: int = _int_env("LOG_CHANNEL", -1002401148544)
BACKUP_FILE_JSON: str = os.getenv("BACKUP_FILE_JSON", str(BASE_DIR / "backup_file.json"))
FORWARD_DM_TO_OWNER: bool = os.getenv("FORWARD_DM_TO_OWNER", "1") != "0"

# ───────────────────────── LINKS & SUPPORT ─────────────────────────
SUPPORT_CHAT: str = os.getenv("SUPPORT_CHAT", "@Eldian_Bot_Support").strip()
SUPPORT_URL: str = os.getenv("SUPPORT_URL", "https://t.me/Eldian_Bot_Support").strip()
OWNER_URL: str = os.getenv("OWNER_URL", f"tg://user?id={BOT_OWNER_ID}").strip()
SOURCE_URL: str = os.getenv("SOURCE_URL", "https://github.com/").strip()
_raw_footer = os.getenv("FOOTER_TEXT", "Powered by Eldian Network").strip()
if _raw_footer.lower() == "powered by guardian defender network":
    _raw_footer = "Powered by Eldian Network"
FOOTER_TEXT: str = _raw_footer

# ───────────────────────── UI / RICH PANEL SWITCHES ─────────────────────────
RICH_PANELS: bool = os.getenv("RICH_PANELS", "1") != "0"
RICH_FANCY: bool = os.getenv("RICH_FANCY", "1") != "0"

# ───────────────────────── HIGH-THROUGHPUT TUNING ─────────────────────────
CONCURRENT_UPDATES: int = _int_env("CONCURRENT_UPDATES", 256)
HTTP_POOL_SIZE: int = _int_env("HTTP_POOL_SIZE", 256)
MONGO_MAX_POOL: int = _int_env("MONGO_MAX_POOL", 100)

# ───────────────────────── PREMIUM EMOJI IDS ─────────────────────────
PREMIUM_EMOJIS: dict[str, str] = {
    "✨": "5172834782823842584",
    "🎧": "5316553657087435063",
    "🎶": "5222472119295684375",
    "⭐️": "4983748881977181112",
    "⭐": "6325561102641927478",
    "🌙": "6084896870818124643",
    "💫": "5134202243486057363",
    "🔥": "5116414868357907335",
    "🌐": "5447410659077661506",
    "🌍": "5224450179368767019",
    "👤": "5256143829672672750",
    "💖": "5470080737711502911",
    "👑": "6186180179707042232",
    "🔐": "5197288647275071607",
    "⚡": "6222259738944477212",
    "🎉": "5215628200578655810",
    "🔄": "5292226786229236118",
    "🔧": "5258023599419171861",
    "✉️": "5253742260054409879",
    "✉": "5253742260054409879",
    "❤️": "5994818440114736841",
    "❤": "5994818440114736841",
    "🔘": "5116444615301399317",
    "💊": "5134469678214677470",
    "🐾": "5084923566848213749",
    "💎": "5411508005248187931",
}

HELP_EMOJI_IDS: list[str] = [
    "5411508005248187931",  # 💎
    "5172834782823842584",  # ✨
    "5256143829672672750",  # 👤
    "5316553657087435063",  # 🎧
    "6084896870818124643",  # 🌙
    "5447410659077661506",  # 🌐
]
MAIN_ADD_EMOJI_ID: str = "5411508005248187931"       # 💎
MAIN_SUPPORT_EMOJI_ID: str = "5447410659077661506"   # 🌐
MAIN_OWNER_EMOJI_ID: str = "6186180179707042232"     # 👑
MAIN_COMMANDS_EMOJI_ID: str = "5172834782823842584"  # ✨
MAIN_SOURCE_EMOJI_ID: str = "5224450179368767019"    # 🌍
NAV_NEXT_EMOJI_ID: str = "5292226786229236118"       # 🔄
NAV_PREV_EMOJI_ID: str = "5292226786229236118"       # 🔄
NAV_CLOSE_EMOJI_ID: str = "5116414868357907335"      # 🔥
NAV_BACK_EMOJI_ID: str = "5134202243486057363"       # 💫

UNMUTE_ICON: str = "5990298240438768155"
ON_ICON: str = "5116444615301399317"                 # 🔘

MODULE_EMOJI: dict[str, str] = {
    "log channel": "5253742260054409879",    # ✉️
    "locks": "5197288647275071607",          # 🔐
    "pin": "6325561102641927478",            # ⭐
    "purge": "5116414868357907335",          # 🔥
    "quotly": "5172834782823842584",         # ✨
    "stickers": "5215628200578655810",       # 🎉
    "instagram": "5220046725493828505",      # ✨
    "fun": "5470080737711502911",            # 💖
    "wordseek": "5134202243486057363",       # 💫
    "request": "5992366082508198347",
    "greeting": "5215628200578655810",       # 🎉
    "admin": "6186180179707042232",          # 👑
    "afk": "6084896870818124643",            # 🌙
    "moderation": "6222259738944477212",     # ⚡
    "filter": "5258023599419171861",         # 🔧
    "guardian": "5197288647275071607",       # 🔐
    "clean command": "5292226786229236118",  # 🔄
    "blocklist": "5134469678214677470",      # 💊
    "music": "5222472119295684375",          # 🎶
    "nightmode": "6084896870818124643",      # 🌙
    "couple": "5994818440114736841",         # ❤️
    "userinfo": "5256143829672672750",       # 👤
    "global": "5224450179368767019",         # 🌍
}

# ───────────────────────── HANDLER GROUPS (STRICTLY DISJOINT) ─────────────────────────
ANTIFLOOD_GROUP: int = -6
REQUEST_VERIFY_START_GROUP: int = -5
FILTERS_GROUP: int = -4
NIGHTMODE_GROUP: int = -3
PANEL_GROUP: int = -2
GLOBAL_ACTION_WATCHER_GROUP: int = 1
GUARDIAN_GROUP: int = 3
WORDFILTER_GROUP: int = 5
DEFENDER_GROUP: int = 7
LOCKS_GROUP: int = 10
NSFW_GROUP: int = 41
BACKUP_CHANNEL_GROUP: int = 45
WELCOME_GROUP: int = 50
ANNOUNCEMENTS_GROUP: int = 52
WORDSEEK_GROUP: int = 55
REQUEST_JOIN_GROUP: int = 56
REQUEST_DM_GROUP: int = 57
INSTAGRAM_GROUP: int = 58
DM_FORWARD_GROUP: int = 94
LOGCHANNEL_POST_GROUP: int = 95
LOGCHANNEL_FWD_GROUP: int = 96
TRACKER_GROUP: int = 97
LOGCHANNEL_EVENT_GROUP: int = 98
CLEANCMD_GROUP: int = 99

# ───────────────────────── WORD FILTER PATH ─────────────────────────
UNAUTHORIZED_WORDS_FILE: Path = DATA_DIR / "unauthorized_words.json"


# Namespace alias so modules doing `from config import config` also work seamlessly
class _ConfigNamespace:
    def __getattr__(self, name: str):
        return globals()[name]


config = _ConfigNamespace()
