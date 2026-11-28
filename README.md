<div align="center">

<!-- Animated Wave Header -->
<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0f172a,50:4f46e5,100:ec4899&height=210&section=header&text=Nobara%20%E2%80%A2%20Group%20Defender&fontSize=46&fontColor=ffffff&fontAlignY=38&animation=twinkling&desc=Max-Tier%20Telegram%20Group%20Defense%20%7C%20PTB%20v22%20%7C%20MongoDB&descAlignY=62&descSize=18" width="100%" alt="Nobara Group Defender Banner" />

<!-- Animated Typing SVG -->
<a href="https://github.com/Eldian-Network/Nobara">
  <img src="https://readme-typing-svg.demolab.com?font=Fira+Code&weight=600&size=21&duration=3000&pause=900&color=A855F7&center=true&vCenter=true&multiline=true&repeat=true&width=780&height=70&lines=%F0%9F%9B%A1%EF%B8%8F+Anti-Edit+%E2%80%A2+Anti-Media+%E2%80%A2+AI+NSFW+Guard+%E2%80%A2+3%2C800%2B+WordFilter;%E2%9A%A1+3%2C000+req%2Fmin+%2B+100k+watcher+msgs%2Fmin+Flood-Wait+Engine;%E2%9C%A8+Bot+API+10.x+Rich+Panels+%E2%80%A2+34+Locks+%E2%80%A2+Rose+Antiflood+%E2%80%A2+MongoDB" alt="Typing SVG" />
</a>

<br/>

<!-- Badges -->
<p>
  <img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" />
  <img src="https://img.shields.io/badge/PTB-v22.8-26A5E4?style=for-the-badge&logo=telegram&logoColor=white" alt="python-telegram-bot" />
  <img src="https://img.shields.io/badge/MongoDB-Local%20Async-47A248?style=for-the-badge&logo=mongodb&logoColor=white" alt="MongoDB" />
  <img src="https://img.shields.io/badge/Rich%20Panels-Bot%20API%2010.x-8B5CF6?style=for-the-badge&logo=sparkles&logoColor=white" alt="Rich Panels" />
  <img src="https://img.shields.io/badge/Tests-16%2F16%20Passing-10B981?style=for-the-badge&logo=pytest&logoColor=white" alt="Tests" />
</p>

<!-- Animated Gradient Divider -->
<img src="https://user-images.githubusercontent.com/73097560/115834477-dbab4500-a447-11eb-908a-139a6edaec5c.gif" width="100%" alt="divider" />

</div>

## ✨ Overview

**Nobara Group Defender** is a high-throughput, modular Telegram Group Defender & Management bot engineered on **`python-telegram-bot` (PTB v22)** and **local-hosted MongoDB** (`pymongo.AsyncMongoClient`).

Built for real-world high-traffic communities (**3,000 API req/min + 100,000 incoming watcher msgs/min**), it pairs a custom **adaptive `RetryAfter` Flood-Wait Engine** and **`TTLCache` hot-path layer** with unified **Bot API 10.x Rich Panels**, **mathematical bold-italic typography**, **coloured inline buttons with custom premium emoji IDs**, and **automatic private DM message effects**.

---

## 🧭 System Architecture

```mermaid
flowchart LR
    TG["Telegram Bot API (PTB v22)"] --> RL["MaxTierRateLimiter<br/>Global + Per-Chat Buckets<br/>429 Circuit Breaker & Load Shed"]
    RL --> DISP["Disjoint Handler Groups<br/>-6 → 99 (Zero Collisions)"]
    DISP --> W1["Defense Watchers<br/>Antiflood • Guardian • WordFilter<br/>34 Locks • NSFW AI • NightMode"]
    DISP --> W2["Community & Admin<br/>3-Page Promote • Filters • Welcome<br/>Announcements • LogChannel • TagAll"]
    DISP --> W3["UI & Utilities<br/>Rich Panels • 39 Fonts • Couple/Waifu<br/>Fun • Uploader • Stats • Broadcast"]
    W1 & W2 & W3 --> CACHE["TTLCache Layer<br/>(99% DB Write Reduction)"]
    CACHE --> MONGO[("Local MongoDB<br/>Pool=100 + Auto-Backup")]
```

---

## 🔥 Core Capabilities

<table>
<tr>
<td width="50%" valign="top">

### 🛡️ Multi-Layer Group Defense
- **Guardian (`modules/guardian.py`)** — Restart-safe delayed deletion (`1m–6h`) for edited messages, media, or both, with owner-only permits & Anonymous Admin owner verification.
- **NSFW AI Guard (`modules/nsfw.py`)** — Dual-model detection (NudeNet + GantMan ONNX), multi-frame `ffmpeg` video/GIF extraction, sticker thresholds, LRU cache, and 3-strike auto-mute.
- **Unauthorized Word Filter (`modules/wordfilter.py`)** — **3,819** categorized English, Hinglish & Hindi (Devanagari) moderation terms defeating NFKD fancy-font, zero-width, stretched-letter & leetspeak bypasses.
- **34 Granular Locks (`modules/locks.py`)** — `url`, `invitelink`, `botlink`, `rtl`, `rich`, `anonchannel`, `forward*`, `bot`, `album`, `emojicustom`, `spoiler`, etc., plus `/approve` whitelist & 3-column Rich Panel `/locktypes`.
- **Rose-Style Antiflood (`modules/antiflood.py`)** — Consecutive & timed flood windows, album dedup, `ban/mute/kick/tban/tmute/delete` modes, and Rich Panel Undo buttons.
- **Night Mode (`modules/nightmode.py`)** — Automatic 12:00 AM–07:00 AM IST sticker & GIF lock with scheduled announcements.

</td>
<td width="50%" valign="top">

### ⚡ High-Throughput & Administration
- **Max-Tier Flood Guard (`resilience.py`)** — Custom `BaseRateLimiter` with priority moderation lanes, per-chat & global 429 cooldown circuit breakers, jittered network retries, load shedding, and `CommandThrottle`.
- **3-Page Admin Promotion Panel (`modules/admin.py`)** — Maki-style 2×2 coloured Rich Panel toggling all **12 Telegram admin rights** (`success` green ON / `danger` red OFF) across 3 pages with `Confirm` / `Cancel`, `/fullpromote`, `/demote`, `/title`, and `/admins`.
- **Global Actions & Staff Hierarchy (`modules/global_actions.py`, `modules/roleassign.py`)** — O(1)-cached `/gban`, `/gmute`, `/ungbanall`, `/ungmuteall`, plus `Owner → Hokage → Jonin → Chunin → Genin` staff assignment.
- **Rose Filters & Greetings (`modules/filters_mod.py`, `modules/welcome.py`)** — Entity-preserving + Bot API 10.x rich auto-replies, Rose-style coloured buttons, Welcome/Goodbye/Rules, and `/botperms`.
- **Log Channel, Announcements, Purge & Clean Command** — Full audit logging to linked channels, live chat action announcements, 100-chunk `/purge` / `/spurge`, and group `/cleancommand`.
- **Fun, Community & Ops** — `/couple`, `/waifu`, 25+ SFW anime reactions, 39 Unicode `/fonts`, image/text `/tgm` & `/tgt` uploader, `/tagall`, text-only `/info`, `/alive`, `/stats`, hidden `/broadcast` & `/startlogs`, 6-hour MongoDB `/backup` & `/restart`, and legacy `Nobara` DB migration.

</td>
</tr>
</table>

---

## 📚 Command Reference

All commands support both **`/`** and **`.`** prefixes (e.g. `/setdelay 5m` or `.setdelay 5m`).

<details>
<summary><b>🛡️ Guardian, NSFW Guard & Unauthorized Word Filter</b></summary>

| Command | Description |
| :--- | :--- |
| `.setdelay <1m-6h\|off>` | Delete both edits & media after delay |
| `.editdelay <1m-6h\|off>` | Delete edited messages only after delay |
| `.mediadelay <1m-6h\|off>` | Delete media only after delay |
| `.guard [on\|off]` | Open Guardian Rich Panel or toggle |
| `.permit` / `.unpermit` / `.permitlist` | Owner-only Guardian whitelist (with anon-admin verification) |
| `.nsfw [on\|off\|level\|safe\|safepack\|ban\|banpack\|test\|clear]` | Configure AI NSFW Guard |
| `.wf` / `.wordfilter [on\|off\|mode\|add\|del\|allow\|cat\|check]` | Manage 3,819-term Hindi/English unauthorized text filter |

</details>

<details>
<summary><b>🔒 Locks (34), Rose Antiflood, Night Mode & Anti-Raid</b></summary>

| Command | Description |
| :--- | :--- |
| `.lock <type(s)>` / `.unlock <type(s)>` | Lock or unlock any of the 34 content types |
| `.locks` / `.locktypes` | View active locks or interactive 3-column Rich Panel of all 34 types |
| `.approve` / `.unapprove` / `.unapproveall` / `.approved` | Manage lock-exempt users |
| `.flood` / `.setflood <n\|off>` / `.setfloodtimer <n> <dur>` | Configure Rose-style consecutive & timed antiflood |
| `.floodmode <ban\|mute\|kick\|tban\|tmute\|delete>` / `.clearflood` | Configure flood punishment & message cleanup |
| `.nightmode [on\|off]` | Lock stickers & GIFs automatically from 12 AM–7 AM IST |
| `.raid <on\|off>` | Auto-kick newly joining accounts during raids |

</details>

<details>
<summary><b>👑 Admin Promotion, Moderation, Purge & Clean Command</b></summary>

| Command | Description |
| :--- | :--- |
| `.promote [title]` | Open 3-page 2×2 Rich Panel rights selector (all 12 rights) |
| `.fullpromote [title]` / `.demote` | Full admin promotion or full demotion |
| `.title <text>` / `.admins` | Set custom admin title / view group staff list |
| `.ban` / `.unban` / `.kick` / `.mute [dur]` / `.unmute` | Moderation actions with Rich Panel Undo buttons |
| `.warn` / `.unwarn` / `.warns` / `.resetwarns` | Persistent MongoDB warning system |
| `.purge` / `.spurge` / `.del` / `.pin` / `.unpin` | Bulk 100-chunk purge, fast delete & pinning |
| `.cleancommand <all\|admin\|users>` / `.keepcommand` | Auto-delete commands after execution |

</details>

<details>
<summary><b>🔍 Filters, Greetings, Announcements & Log Channel</b></summary>

| Command | Description |
| :--- | :--- |
| `.filter <kw>` / `.unfilter <kw>` / `.filters` / `.unfilterall` | Entity, media & Rich Message auto-reply filters |
| `.setwelcome` / `.welcome` / `.resetwelcome` / `.cleanwelcome` | Rich welcome messages with fillings & Rose buttons |
| `.setgoodbye` / `.goodbye` / `.resetgoodbye` / `.cleangoodbye` | Goodbye messages when members leave |
| `.setrules` / `.rules` / `.botperms` | Group rules & bot permission audit |
| `.announcement` | Toggle live group announcements for admin actions |
| `.setlog` / `.unsetlog` / `.logchannel` | Owner-only linked audit log channel setup |

</details>

<details>
<summary><b>🎉 Fun, Community, Utilities & Owner Operations</b></summary>

| Command | Description |
| :--- | :--- |
| `.couple` (`Nibba Nibbi`) / `.waifu` (`Waifuu`) | 24h Couple & Waifu of the Day |
| `.hug` / `.kiss` / `.pat` / `.slap` / `.kickk` / `.kill` + 25 SFW tags | Interactive actions & `waifu.pics` reactions |
| `.font <text>` / `.fonts` / `.style <name> <text>` | 39 interactive Unicode font styles (2 pages) |
| `.tgm` (images) / `.tgt` (text) | Catbox/IMGBB/tmpfiles & Pastebin/dpaste uploader |
| `.tagall` / `.etagall` / `@all` / `@eall` / `.cancel` | Flood-safe group mentioner |
| `.id` / `.info` / `.settag` / `.setbio` | ID lookup & text-only User Info Rich Panel |
| `.alive` / `.stats` / `.settings` / `.help` | Live ping, Resilience/MongoDB telemetry & dashboards |
| `.gmute` / `.ungmute` / `.gban` / `.ungban` / `.ungmuteall` / `.ungbanall` | Owner/Dev global actions |
| `.assign` / `.unassign` / `.staffs` / `.snipe` | Bot staff hierarchy & direct snipe |
| `.broadcast` / `.startlogs` / `.backup` / `.restore` / `.restart` / `.migratedb` | Hidden owner broadcast, start logs, DB backup & Nobara migration |

</details>

---

## 🚀 Quick Start

### 1. Prerequisites
- Python **3.10+**
- Local **MongoDB** (`mongod` + optional `mongodump`/`mongorestore` for `/backup`)
- Optional: `ffmpeg` (for multi-frame NSFW video/GIF scanning)

### 2. Clone & Configure

```bash
git clone https://github.com/Eldian-Network/Nobara.git
cd Nobara

cp .env.example .env
# Edit .env and set BOT_TOKEN, BOT_OWNER_ID, OWNERS, DEVS, LOG_CHANNEL
```

### 3. Install Dependencies

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Optional: enable AI NSFW media scanning
.venv/bin/pip install nudenet onnxruntime numpy
```

### 4. Migrate Legacy `Nobara` MongoDB Data (Optional)

If upgrading from the previous `Nobara` Pyrogram bot database:

```bash
# Preview existing collections without writing
.venv/bin/python scripts/migrate_nobara.py --dry-run

# Import all users (total_users + user_collection), groups (total_chats),
# custom tags/bios, announcements, gmute & gban cleanly
.venv/bin/python scripts/migrate_nobara.py
```

*(You can also trigger this from Telegram with `/migratedb Nobara` or enable `AUTO_MIGRATE_NOBARA=1` in `.env`.)*

### 5. Run & Verify

```bash
# Run unit & async resilience test suite (16 tests)
.venv/bin/python -m unittest discover -s tests -v

# Start the bot
.venv/bin/python bot.py
```

---

<div align="center">

<!-- Animated Wave Footer -->
<img src="https://capsule-render.vercel.app/api?type=waving&color=0:ec4899,50:4f46e5,100:0f172a&height=120&section=footer&text=Powered%20by%20Eldian%20Network&fontSize=18&fontColor=ffffff&fontAlignY=72&animation=fadeIn" width="100%" alt="Footer Banner" />

</div>
