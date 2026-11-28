"""WordSeek — Ultimate 4/5/6-letter Word Guessing Game with Rich Table Leaderboards."""
import html
import logging
import os
import platform
import random
import re
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest
from telegram.ext import (
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import config
import database as dbase
import words
from common import dual_command, private_effect_kwargs

log = logging.getLogger("wordseek")

# ---------- Startup ----------
START_TIME = time.time()


# ---------- Env / Config ----------
def _load_admins():
    ids = set(config.ADMIN_USERS)
    raw = os.environ.get("ADMIN_USERS", "")
    for x in raw.split(","):
        x = x.strip()
        if x.isdigit():
            ids.add(int(x))
    return sorted(ids)


ADMIN_USERS = _load_admins()
SUGGESTIONS_CHANNEL = config.SUGGESTIONS_CHANNEL or os.environ.get("SUGGESTIONS_CHANNEL", "")

# ---------- Game state ----------
active_games = {}
chat_levels = {}
chat_wins = {}
last_played = {}

HELP_TXT = (
    "<blockquote>🔍 𝙒𝙤𝙧𝙙𝙎𝙚𝙚𝙠 🔍</blockquote>\n\n"
    "<i>🎯 The Ultimate Word Guessing Challenge</i>\n\n"
    "🎮 <b>How to Play:</b>\n"
    "• Start with <code>/new</code>, <code>/new4</code>, <code>/new5</code> or <code>/new6</code>\n"
    "• <code>/new</code> = default 5-letter game\n"
    "• Type your guess (just the word)\n"
    "• Feedback:\n"
    "   🟩 correct letter, correct spot\n"
    "   🟨 correct letter, wrong spot\n"
    "   🟥 letter not in the word\n"
    "• Max 30 guesses per game\n\n"
    "⚡ <b>Controls:</b>\n"
    "<code>/hint</code> — Reveal one letter (−5 pts)\n"
    "<code>/end</code> — End current game\n\n"
    "📊 <code>/leaderboard [today|week|month|year|all]</code>\n"
    "<code>/myscore</code> — personal score\n"
    "<code>/suggestword &lt;word&gt;</code> — suggest a new word\n"
)

COMMANDS = [
    ("new", "Start a default 5-letter WordSeek game"),
    ("new4", "Start a 4-letter WordSeek game"),
    ("new5", "Start a 5-letter WordSeek game"),
    ("new6", "Start a 6-letter WordSeek game"),
    ("hint", "Get a hint for the current game"),
    ("leaderboard", "Show WordSeek leaderboard (time filter supported)"),
    ("myscore", "View your personal WordSeek score"),
    ("suggestword", "Suggest a new word"),
    ("end", "End the current WordSeek game"),
]


# ---------- Utils ----------
def to_math_bold(text):
    res = []
    for ch in text:
        if "A" <= ch <= "Z":
            res.append(chr(ord(ch) - 65 + 0x1D5D4))
        elif "a" <= ch <= "z":
            res.append(chr(ord(ch) - 97 + 0x1D5EE))
        elif "0" <= ch <= "9":
            res.append(chr(ord(ch) - 48 + 0x1D7EC))
        else:
            res.append(ch)
    return "".join(res)


def get_guess_result(guess, target):
    result = [None] * len(guess)
    target_list = list(target)
    guess_list = list(guess)

    for i in range(len(guess)):
        if guess_list[i] == target_list[i]:
            result[i] = "🟩"
            target_list[i] = None

    for i in range(len(guess)):
        if result[i] is None:
            if guess_list[i] in target_list:
                result[i] = "🟨"
                target_list[target_list.index(guess_list[i])] = None
            else:
                result[i] = "🟥"

    return "".join(result)


def is_valid_guess(word, length):
    """Real word -> accepted. Near-miss (1 letter off / 2 letters swapped, pronounceable)
    -> accepted too so the game stays fun. Gibberish -> rejected."""
    if ACCEPT_NEAR_MISS:
        return words.is_near_word(word, length)
    return words.is_valid_word(word, length)


# ---------- Chat vs Game detection ----------
GUESS_RE = re.compile(r"[a-z]+")           # a guess = ONE token of pure a-z letters
REPEAT_RE = re.compile(r"(.)\1{2,}")       # hiiii, okkkk, yessss -> chat, not a guess
IGNORE_REPLIES_TO_HUMANS = True            # reply to another member = normal chat
SHOW_WINNER_DETAILS = False                # True = show 'Solved by' / 'Players' in the win message
ACCEPT_NEAR_MISS = False                   # master = exact dictionary only
INVALID_NOTICE_COOLDOWN = 0                # seconds between "not a valid word" notices per chat
last_invalid_notice = {}


def _is_chat_context(msg):
    """True if this message is obviously a conversation, not a game guess."""
    if getattr(msg, "forward_origin", None) or getattr(msg, "forward_date", None):
        return True
    if getattr(msg, "via_bot", None):
        return True
    r = getattr(msg, "reply_to_message", None)
    if IGNORE_REPLIES_TO_HUMANS and r is not None:
        # forum topics: every message "replies" to the topic-creation service message
        if getattr(r, "forum_topic_created", None) is not None:
            return False
        ru = getattr(r, "from_user", None)
        if ru is not None and not ru.is_bot:
            return True      # replying to another member -> chatting with them
    return False


# Points = 30 - guesses_used - (hints * 5)
def calculate_points(guesses_used, hints_taken):
    """
    Base 30 = max guesses limit.
    Points = 30 - guesses_used - (hints_taken * 5)
    Minimum 1 point.
    """
    base = 30
    points = base - guesses_used - (hints_taken * 5)
    return max(1, points)


def get_level_word_list(level, length):
    if length == 4:
        if level == 1:
            return words.EASY_WORDS_4
        elif level == 2:
            return words.MEDIUM_WORDS_4
        else:
            return words.HARD_WORDS_4 + words.MEDIUM_WORDS_4
    elif length == 5:
        if level == 1:
            return words.EASY_WORDS_5
        elif level == 2:
            return words.MEDIUM_WORDS_5
        else:
            return words.HARD_WORDS_5 + words.MEDIUM_WORDS_5
    elif length == 6:
        if level == 1:
            return words.EASY_WORDS_6
        elif level == 2:
            return words.MEDIUM_WORDS_6
        else:
            return words.HARD_WORDS_6 + words.MEDIUM_WORDS_6
    return []


def update_chat_level(chat_id):
    wins = chat_wins.get(chat_id, 0)
    if wins < 3:
        chat_levels[chat_id] = 1
    elif wins < 7:
        chat_levels[chat_id] = 2
    else:
        chat_levels[chat_id] = 3


async def get_word_for_game(chat_id, length):
    if time.time() - last_played.get(chat_id, 0) > 3600:
        chat_levels[chat_id] = 1
        chat_wins[chat_id] = 0

    update_chat_level(chat_id)
    level = chat_levels.get(chat_id, 1)
    word_list = get_level_word_list(level, length)

    if not word_list:
        if length == 4:
            word_list = words.WORDS_4 or words.EASY_WORDS_4
        elif length == 5:
            word_list = words.WORDS_5 or words.EASY_WORDS_5
        else:
            word_list = words.WORDS_6 or words.EASY_WORDS_6

    if not word_list:
        return None

    history = await dbase.wordseek_get_history(chat_id)
    available = [w for w in word_list if w not in history]

    if len(available) < 10:
        keep_recent = history[-5:] if len(history) >= 5 else history
        await dbase.wordseek_reset_history(chat_id, keep_recent)
        available = [w for w in word_list if w not in keep_recent]
        if not available:
            available = word_list

    word = random.choice(available)
    await dbase.wordseek_add_history(chat_id, word)
    return word


# ---------- Game flow ----------
async def new_game(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or not update.message or not update.message.text:
        return
    chat_id = update.effective_chat.id
    if chat_id in active_games:
        await ctx.bot.send_message(
            chat_id,
            "⚠️ A game is already active! Use /end to stop it.",
            **private_effect_kwargs(chat_id),
        )
        return

    text = update.message.text.split()[0]
    command = text.split("@")[0].lower().lstrip("./")

    # /new or .new -> default 5 letters
    if command == "new":
        length = 5
    elif command.endswith("4"):
        length = 4
    elif command.endswith("5"):
        length = 5
    elif command.endswith("6"):
        length = 6
    else:
        return

    word = await get_word_for_game(chat_id, length)
    if not word:
        await ctx.bot.send_message(
            chat_id,
            "⚠️ <b>WordSeek dictionary not loaded.</b>\n"
            "Upload <code>words.json</code> (and <code>all-four.json</code>, "
            "<code>all-five.json</code>, <code>all-six.json</code>) to the repository root and restart.",
            parse_mode="HTML",
            **private_effect_kwargs(chat_id),
        )
        return

    active_games[chat_id] = {
        "word": word,
        "length": length,
        "guesses": [],
        "max_guesses": 30,
        "status": "active",
        "hints_taken": 0,
        "start_time": time.time(),
    }

    board_text = f"<blockquote><b>Game started! Guess the {length}-letter word!</b></blockquote>\n\n"
    board_text += f"<b>{length}-letter mode · 0/30</b>"

    await ctx.bot.send_message(
        chat_id,
        board_text,
        parse_mode="HTML",
        **private_effect_kwargs(chat_id),
    )


async def guess_word(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if msg is None or not msg.text:
        return          # edited / non-text updates
    chat_id = update.effective_chat.id
    game = active_games.get(chat_id)
    if not game or game["status"] != "active":
        return
    user = update.effective_user
    if user is None or user.is_bot:
        return

    text = msg.text.strip().lower()
    length = game["length"]

    # 1) A guess is exactly ONE pure-letter word of the right length.
    #    "axa h", "hello bro", "ok!", "word123" ... are chat -> ignored silently.
    if len(text) != length or not GUESS_RE.fullmatch(text):
        return

    # 2) Replies to other members / forwards / via-bot = conversation
    if _is_chat_context(msg):
        return

    if text in game["guesses"]:
        await ctx.bot.send_message(chat_id, "⚠️ <b>Already guessed this word. Try another!</b>", parse_mode="HTML")
        return

    # 4) Dictionary check (exact)
    if not is_valid_guess(text, length):
        now = time.time()
        if now - last_invalid_notice.get(chat_id, 0) >= INVALID_NOTICE_COOLDOWN:
            last_invalid_notice[chat_id] = now
            await ctx.bot.send_message(
                chat_id,
                f"❌ <b>{html.escape(text)}</b> is not a valid {length}-letter word.",
                parse_mode="HTML",
            )
        return

    # 5) Accepted guess -> remember WHO played it
    players = game.setdefault("players", {})
    p = players.setdefault(user.id, {"name": user.first_name or "Player", "count": 0})
    p["count"] += 1
    game.setdefault("guess_by", []).append(user.id)

    game["guesses"].append(text)
    guess_count = len(game["guesses"])

    board_lines = []
    for g in game["guesses"]:
        result = get_guess_result(g, game["word"])
        spaced_result = " ".join(result)
        board_lines.append(f"{spaced_result}  {to_math_bold(g.upper())}")

    board_text = f"<b>{game['length']}-letter mode · {guess_count}/30</b>\n\n" + "\n".join(board_lines)

    if text == game["word"]:
        game["status"] = "ended"
        user_id = update.effective_user.id
        user_name = update.effective_user.first_name or "Player"

        # Points = 30 - guesses_used - (hints * 5)
        points = calculate_points(guess_count, game["hints_taken"])

        await dbase.wordseek_add_score(chat_id, user_id, user_name, points, game["length"])

        chat_wins[chat_id] = chat_wins.get(chat_id, 0) + 1
        update_chat_level(chat_id)
        last_played[chat_id] = time.time()

        reactions = ["👍", "🔥", "🎉", "❤", "🥰", "👏", "🤩", "💯"]
        try:
            await update.message.set_reaction(random.choice(reactions))
        except Exception:
            pass

        win_text = (
            f"🎉 <b>Congrats! You guessed it correctly.</b>\n"
            f"<b>Correct Word:</b> {text}\n"
            f"<b>Guesses used:</b> {guess_count}\n"
            f"<b>Added {points} to the leaderboard.</b>"
        )
        if SHOW_WINNER_DETAILS:
            win_text += f"\n<b>Solved by:</b> {html.escape(user_name or 'Player')}"
            if len(game.get("players", {})) > 1:
                team = ", ".join(f"{html.escape(v['name'][:12])} ({v['count']})" for v in game["players"].values())
                win_text += f"\n<b>Players:</b> {team}"

        await ctx.bot.send_message(
            chat_id,
            f"<blockquote>{win_text}</blockquote>\n\n"
            f"Start with /new{game['length']}",
            parse_mode="HTML",
            reply_to_message_id=update.message.message_id,
        )
        del active_games[chat_id]
        return

    if guess_count >= 30:
        game["status"] = "ended"
        last_played[chat_id] = time.time()
        over_text = "😔 <b>Game over! No one guessed the word.</b>"
        await ctx.bot.send_message(
            chat_id,
            f"<blockquote>{over_text}</blockquote>\n\n"
            f"Start with /new{game['length']}",
            parse_mode="HTML",
        )
        del active_games[chat_id]
        return

    await ctx.bot.send_message(chat_id, board_text, parse_mode="HTML")


# ---------- Hint ----------
async def hint_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in active_games:
        await ctx.bot.send_message(
            chat_id,
            "❌ No active game in this chat!",
            **private_effect_kwargs(chat_id),
        )
        return
    game = active_games[chat_id]
    if game["status"] != "active":
        return

    word, length = game["word"], game["length"]
    revealed_indices = set()
    for guess in game["guesses"]:
        for i in range(length):
            if guess[i] == word[i]:
                revealed_indices.add(i)

    unrevealed = [i for i in range(length) if i not in revealed_indices]
    if not unrevealed:
        await ctx.bot.send_message(
            chat_id,
            "🤔 You already know all the letters!",
            **private_effect_kwargs(chat_id),
        )
        return

    hint_index = random.choice(unrevealed)
    hint_letter = word[hint_index].upper()
    game["hints_taken"] = game.get("hints_taken", 0) + 1

    await ctx.bot.send_message(
        chat_id,
        f"💡 <b>Hint:</b> Letter at position <b>{hint_index + 1}</b> is <b>{hint_letter}</b>.\n"
        f"<i>(−5 points from your final score!)</i>",
        parse_mode="HTML",
        **private_effect_kwargs(chat_id),
    )


# ---------- Leaderboard ----------
LB_EMOJI_ID = "5989952018830069575"          # premium emoji (selected button only)
LB_BULLET_ID = "5992513524440502236"          # premium emoji for rank 4+ bullets (text only)
LB_BULLET = f'<tg-emoji emoji-id="{LB_BULLET_ID}">⚪</tg-emoji>'
LB_TIME_LABEL = {
    "today": "Today",
    "week": "This Week",
    "month": "This Month",
    "year": "This Year",
    "all": "All Time",
}


def _lb_keyboard(scope, length, tkey):
    """Row 1: 4/5/6 letters   Row 2: Global / This chat. All blue, selected one gets premium emoji."""
    def btn(label, selected, data):
        kw = {"style": "primary"}                       # blue button
        if selected:
            kw["icon_custom_emoji_id"] = LB_EMOJI_ID    # premium emoji on selected
        return InlineKeyboardButton(label, callback_data=data, api_kwargs=kw)

    return InlineKeyboardMarkup([
        [btn(f"{n} letters", length == n, f"wsl:{scope}:{n}:{tkey}") for n in (4, 5, 6)],
        [
            btn("Global", scope == "global", f"wsl:global:{length}:{tkey}"),
            btn("This chat", scope == "chat", f"wsl:chat:{length}:{tkey}"),
        ],
    ])


def _lb_name(doc):
    name = html.escape(str(doc.get("name") or "Unknown"))
    uid = doc.get("user_id")
    if uid:
        return f'<a href="tg://user?id={uid}">{name}</a>'
    return name


async def _lb_build(chat_id, scope, length, tkey):
    scores = await dbase.wordseek_get_leaderboard(chat_id, tkey, 10, length, scope)
    title = "Global Leaderboard" if scope == "global" else "WordSeek Leaderboard"
    sub = f"{length} letters · {LB_TIME_LABEL[tkey]}"
    text = f"<blockquote>🏆 <b>{title}</b> 🏆\n<i>({sub})</i></blockquote>\n"
    if not scores:
        return text + "\n<i>No scores yet. Start with /new" + str(length) + "</i>"

    medals = ["🥇", "🥈", "🥉"]
    top = [f"{medals[i]} {_lb_name(d)} - {d['score']:,} pts" for i, d in enumerate(scores[:3])]
    text += "\n<blockquote>" + "\n".join(top) + "</blockquote>"
    rest = [f"{LB_BULLET} {_lb_name(d)} - {d['score']:,} pts" for d in scores[3:10]]
    if rest:
        text += "\n<blockquote>" + "\n".join(rest) + "</blockquote>"
    return text


# ---- Rich (Bot API 10.3 table) version, Crocodile-style ----
LB_MEDALS = ["🥇", "🥈", "🥉"]


def _lb_cell(text, align="left", header=False):
    c = {"text": text, "align": align, "valign": "middle"}
    if header:            # is_header => highlighted cell background (like Name/Username/Status)
        c["is_header"] = True
    return c


def _lb_rich_name(doc):
    name = str(doc.get("name") or "Unknown")
    uid = doc.get("user_id")
    if uid:      # clickable blue mention
        return {
            "type": "text_mention",
            "text": name,
            "user": {"id": int(uid), "is_bot": False, "first_name": name},
        }
    return name


def _lb_rich_card(scores, scope, length, tkey):
    title = "Global Leaderboard" if scope == "global" else "WordSeek Leaderboard"
    sub = f"{length} letters · {LB_TIME_LABEL[tkey]}"
    # header labels in the special font (same as Nαмє / Uѕєяηαмє / Sтαтυѕ)
    rows = [[
        _lb_cell("#", "center", True),
        _lb_cell("Pʟαʏєʀ", "center", True),
        _lb_cell("Sᴄσʀє", "center"),
    ]]   # score label: no header highlight
    for i, d in enumerate(scores[:10]):
        # rank + name = highlighted (header) cells, score = normal cell
        rows.append([
            _lb_cell(str(i + 1), "center", True),
            _lb_cell(_lb_rich_name(d), "left", True),
            _lb_cell(f"{d['score']:,}", "right"),
        ])
    return {
        "blocks": [
            # highlighted header block (same quote highlight as before)
            {
                "type": "blockquote",
                "blocks": [
                    {"type": "paragraph", "text": {"type": "bold", "text": f"🏆 {title} 🏆"}},
                    {"type": "paragraph", "text": {"type": "italic", "text": f"({sub})"}},
                ],
            },
            {"type": "table", "is_bordered": True, "cells": rows},
        ]
    }


async def _lb_send(ctx, chat_id, scope, length, tkey, reply_to=None):
    scores = await dbase.wordseek_get_leaderboard(chat_id, tkey, 10, length, scope)
    kb = _lb_keyboard(scope, length, tkey)
    eff = private_effect_kwargs(chat_id)
    if scores:
        try:
            kw = {
                "chat_id": chat_id,
                "rich_message": _lb_rich_card(scores, scope, length, tkey),
                "reply_markup": kb.to_dict(),
                **eff,
            }
            if reply_to:
                # sent as a reply => later edits keep premium emoji (Telegram bug #904)
                kw["reply_parameters"] = {
                    "message_id": reply_to,
                    "allow_sending_without_reply": True,
                }
            await ctx.bot.do_api_request("sendRichMessage", api_kwargs=kw)
            return
        except Exception as e:
            log.warning("[wordseek] rich leaderboard failed, using text: %r", e)
    text = await _lb_build(chat_id, scope, length, tkey)
    await ctx.bot.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        reply_markup=kb,
        disable_web_page_preview=True,
        **eff,
    )


async def leaderboard_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = ctx.args or []
    if not args and update.message and update.message.text:
        args = update.message.text.split()[1:]      # ".leaderboard week" style
    tkey = "all"
    if args and args[0].lower() in LB_TIME_LABEL:
        tkey = args[0].lower()

    # default: 5 letters + this chat
    reply_to = update.message.message_id if update.message else None
    await _lb_send(ctx, chat_id, "chat", 5, tkey, reply_to)


async def leaderboard_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, scope, length, tkey = q.data.split(":")
        length = int(length)
    except Exception:
        await q.answer()
        return
    if scope not in ("chat", "global") or length not in (4, 5, 6) or tkey not in LB_TIME_LABEL:
        await q.answer()
        return

    chat_id = q.message.chat_id
    kb = _lb_keyboard(scope, length, tkey)
    scores = await dbase.wordseek_get_leaderboard(chat_id, tkey, 10, length, scope)
    try:
        if scores:
            try:
                await ctx.bot.do_api_request(
                    "editMessageText",
                    api_kwargs={
                        "chat_id": chat_id,
                        "message_id": q.message.message_id,
                        "rich_message": _lb_rich_card(scores, scope, length, tkey),
                        "reply_markup": kb.to_dict(),
                    },
                )
            except BadRequest as e:
                if "not modified" not in str(e).lower():
                    raise
            except Exception as e:
                log.warning("[wordseek] rich edit failed, using text: %r", e)
                raise BadRequest("rich edit failed")
        else:
            raise BadRequest("no scores")
    except BadRequest as e:
        if "not modified" in str(e).lower():
            pass
        else:   # fallback: old text leaderboard (empty board or rich unsupported)
            text = await _lb_build(chat_id, scope, length, tkey)
            try:
                await q.edit_message_text(
                    text,
                    parse_mode="HTML",
                    reply_markup=kb,
                    disable_web_page_preview=True,
                )
            except BadRequest as e2:
                if "not modified" not in str(e2).lower():
                    raise
    await q.answer()


# ---------- Myscore ----------
async def myscore_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    user_name = html.escape(update.effective_user.first_name or "Player")

    score = await dbase.wordseek_get_user_score(chat_id, user_id)

    if score == 0:
        await ctx.bot.send_message(
            chat_id,
            f"📊 <b>{user_name}</b>, no score yet.\n<code>/new</code> to start!",
            parse_mode="HTML",
            **private_effect_kwargs(chat_id),
        )
        return

    score_text = (
        f"📊 <b>Your WordSeek Score</b>\n\n"
        f"👤 <b>Name:</b> {user_name}\n"
        f"🏆 <b>Score:</b> {score} pts\n"
        f"📍 <b>Group:</b> This chat"
    )
    await ctx.bot.send_message(
        chat_id,
        f"<blockquote>{score_text}</blockquote>",
        parse_mode="HTML",
        **private_effect_kwargs(chat_id),
    )


# ---------- Suggest Word ----------
async def suggestword_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    args = ctx.args or []
    if not args and update.message and update.message.text:
        args = update.message.text.split()[1:]
    if not update.message or not args:
        await ctx.bot.send_message(
            chat_id,
            "❌ Usage: <code>/suggestword &lt;word&gt;</code>",
            parse_mode="HTML",
            **private_effect_kwargs(chat_id),
        )
        return

    word = args[0].strip()
    user = update.effective_user

    if " " in word or not word.isalpha():
        await ctx.bot.send_message(
            chat_id,
            "❌ Only single word, letters only.",
            parse_mode="HTML",
            **private_effect_kwargs(chat_id),
        )
        return

    normalized = word.lower()
    existing = set()
    for lst in (words.WORDS_4, words.WORDS_5, words.WORDS_6):
        for w in lst:
            for variant in w.split("/"):
                existing.add(variant.lower())

    if normalized in existing:
        await ctx.bot.send_message(
            chat_id,
            "❌ This word already exists in our database.",
            **private_effect_kwargs(chat_id),
        )
        return

    suggestion_text = (
        f"<blockquote>📝 <b>New Word Suggestion:</b> {html.escape(word)}\n\n"
        f"<b>By:</b> {html.escape(user.first_name or '')}{' ' + html.escape(user.last_name) if user.last_name else ''}\n"
        f"<b>Username:</b> {'@' + user.username if user.username else 'N/A'}\n"
        f"<b>User ID:</b> {user.id}</blockquote>"
    )

    sent = False
    if SUGGESTIONS_CHANNEL:
        try:
            await ctx.bot.send_message(SUGGESTIONS_CHANNEL, suggestion_text, parse_mode="HTML")
            sent = True
        except Exception as e:
            log.warning("Suggestions channel error: %s", e)

    for admin_id in ADMIN_USERS:
        try:
            await ctx.bot.send_message(admin_id, suggestion_text, parse_mode="HTML")
            sent = True
        except Exception as e:
            log.warning("Admin %s error: %s", admin_id, e)

    if sent:
        await ctx.bot.send_message(chat_id, "✅ Suggestion submitted!", **private_effect_kwargs(chat_id))
    else:
        await ctx.bot.send_message(chat_id, "❌ Failed to submit. Try later.", **private_effect_kwargs(chat_id))


# ---------- WordSeek VPS Stats (admin only, /wsstats to avoid clashing with /stats) ----------
def _format_bytes(b):
    if not b:
        return "0 B"
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if b < 1024:
            return f"{b:.2f} {unit}"
        b /= 1024
    return f"{b:.2f} PB"


async def stats_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not update.effective_user:
        return
    if update.effective_user.id not in ADMIN_USERS:
        return

    uptime = time.time() - START_TIME
    hours = int(uptime // 3600)
    minutes = int((uptime % 3600) // 60)

    try:
        import psutil
        mem = psutil.virtual_memory()
        total_mem = mem.total
        used_mem = mem.used
        free_mem = mem.available
        cpu_count = psutil.cpu_count() or 1
        load_avg = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
        cpu_model = platform.processor() or "Unknown"
    except ImportError:
        total_mem = 0
        used_mem = 0
        free_mem = 0
        cpu_count = os.cpu_count() or 1
        load_avg = (0, 0, 0)
        cpu_model = platform.processor() or "Unknown"

    try:
        import resource
        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        bot_rss = rss_kb * 1024
    except Exception:
        bot_rss = 0

    users_count = 0
    groups_count = 0
    try:
        users_count = await dbase.wordseek_get_users_count()
        groups_count = await dbase.wordseek_get_groups_count()
    except Exception:
        pass

    text = "🤖 <b>Bot Statistics</b>\n\n"
    text += "<blockquote>📊 <b>Bot Overview</b>\n"
    text += f"├ Users: {users_count}\n"
    text += f"├ Groups: {groups_count}\n"
    text += f"├ Active WordSeek Games: {len(active_games)}\n"
    text += f"├ Uptime: {hours}h {minutes}m\n"
    text += f"└ PID: {os.getpid()}</blockquote>\n\n"

    text += "<blockquote>🧠 <b>Bot Memory</b>\n"
    text += f"├ RSS: {_format_bytes(bot_rss)}\n"
    text += "└ (approx from resource)</blockquote>\n\n"

    text += "<blockquote>💻 <b>VPS System</b>\n"
    text += f"├ OS: {platform.system()} {platform.release()}\n"
    text += f"├ Arch: {platform.machine()}\n"
    text += f"├ CPUs: {cpu_count}x {(cpu_model.split()[0] if cpu_model else 'CPU')}\n"
    text += f"└ Hostname: {platform.node()}</blockquote>\n\n"

    if total_mem:
        text += "<blockquote>💾 <b>VPS Memory</b>\n"
        text += f"├ Total: {_format_bytes(total_mem)}\n"
        text += f"├ Used: {_format_bytes(used_mem)} ({used_mem / total_mem * 100:.1f}%)\n"
        text += f"└ Free: {_format_bytes(free_mem)} ({free_mem / total_mem * 100:.1f}%)</blockquote>\n\n"

        text += "<blockquote>⚡ <b>VPS Load</b>\n"
        text += f"├ 1min: {load_avg[0]:.2f}\n"
        text += f"├ 5min: {load_avg[1]:.2f}\n"
        text += f"├ 15min: {load_avg[2]:.2f}\n"
        text += f"└ Cores: {cpu_count}</blockquote>\n\n"

        text += "<blockquote>📈 <b>Performance</b>\n"
        text += f"├ System Memory: {bot_rss / total_mem * 100:.3f}%\n"
        text += f"└ Python: {platform.python_version()}</blockquote>"

    chat_id = update.effective_chat.id
    await ctx.bot.send_message(chat_id, text, parse_mode="HTML", **private_effect_kwargs(chat_id))


# ---------- End ----------
async def end_game(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in active_games:
        return
    game = active_games[chat_id]
    length = game["length"]
    del active_games[chat_id]
    last_played[chat_id] = time.time()

    end_text = "🛑 <b>Game ended. The word was hidden.</b>"
    await ctx.bot.send_message(
        chat_id,
        f"<blockquote>{end_text}</blockquote>\n\nStart with /new{length}",
        parse_mode="HTML",
        **private_effect_kwargs(chat_id),
    )


# ---------- Register ----------
def register(app):
    dual_command(app, ["new", "new4", "new5", "new6"], new_game)
    dual_command(app, "hint", hint_cmd)
    app.add_handler(CallbackQueryHandler(leaderboard_cb, pattern=r"^wsl:"))
    dual_command(app, "leaderboard", leaderboard_cmd)
    dual_command(app, "myscore", myscore_cmd)
    dual_command(app, "suggestword", suggestword_cmd)
    dual_command(app, "wsstats", stats_cmd)
    dual_command(app, "end", end_game)

    # Dedicated disjoint group so WordSeek guesses never conflict with other watchers/commands
    app.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & ~filters.Regex(r"^[./]") & filters.ChatType.GROUPS,
            guess_word,
        ),
        group=config.WORDSEEK_GROUP,
    )
