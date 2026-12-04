"""Comprehensive unit & integration tests for Group Defender Bot (PTB)."""
from __future__ import annotations

import json
import unittest

import bot as bot_main
import config
import replies
import resilience
import rich_panel as rp
from cache import TTLCache
from common import (
    B,
    F,
    T,
    esc,
    mention,
    parse_button_rows,
    private_effect_kwargs,
    strip_button_icons,
    strip_custom_emojis,
)
from modules import (
    admin,
    alive,
    announcements,
    anonverify,
    antiflood,
    backup,
    broadcast,
    cleancommand,
    couple,
    defender,
    filters_mod,
    fonts,
    fun,
    guardian,
    instagram,
    locks,
    logchannel,
    nightmode,
    nsfw,
    panels,
    purge,
    quotly,
    request as request_mod,
    roleassign,
    snipe,
    startlogs,
    stats,
    stickers,
    tagall,
    updatepost,
    uploader,
    userinfo,
    welcome,
    wordfilter,
    wordseek,
)
import words


class TestFontAndRichPanel(unittest.TestCase):
    def test_fancy_font_schema(self):
        self.assertEqual(F("abcXYZ"), "𝒂𝒃𝒄𝑿𝒀𝒁")
        self.assertEqual(F("123 !@#"), "123 !@#")

    def test_html_safe_T(self):
        out = T('<b>Hello</b> <code>.setdelay 5m</code> @Eldian_Bot_Support <tg-emoji emoji-id="5411508005248187931">🛡</tg-emoji>')
        self.assertIn("<b>𝑯𝒆𝒍𝒍𝒐</b>", out)
        self.assertIn("<code>.setdelay 5m</code>", out)
        self.assertIn("@Eldian_Bot_Support", out)
        self.assertIn('<tg-emoji emoji-id="5411508005248187931">🛡</tg-emoji>', out)

    def test_styled_button_and_rich_panel(self):
        panel = panels.help_module_panel(0)
        payload = panel.to_rich_payload()
        # Verify native Bot API 10.x rich_message payload uses valid block types (no raw HTML)
        rich_types = {b["type"] for b in payload["blocks"]}
        self.assertTrue(rich_types.issubset({"blockquote", "paragraph", "divider", "buttons", "footer"}))
        self.assertIn("blockquote", rich_types)
        self.assertIn("buttons", rich_types)
        self.assertNotIn("block_quotation", rich_types)
        self.assertNotIn("expandable_block_quotation", rich_types)
        first_quote_txt = payload["blocks"][0]["blocks"][0]["text"]
        if isinstance(first_quote_txt, list):
            joined_txt = "".join(s for s in first_quote_txt if isinstance(s, str))
            self.assertTrue(any(isinstance(s, dict) and s.get("type") == "custom_emoji" for s in first_quote_txt))
        else:
            joined_txt = first_quote_txt
        self.assertNotIn("<b>", joined_txt)
        self.assertNotIn("<tg-emoji", joined_txt)

        # Group /start & /help panel matches unified bold-italic Rich Panel style with native custom_emoji
        from types import SimpleNamespace
        fake_ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"me": SimpleNamespace(username="Nobara_Xprobot")}))
        fake_u = SimpleNamespace(first_name="Sung")
        gp = panels.group_start_panel(fake_ctx, fake_u)
        gp_rich = gp.to_rich_payload()
        self.assertEqual(gp_rich["blocks"][0]["type"], "blockquote")
        gp_segs = gp_rich["blocks"][0]["blocks"][0]["text"]
        self.assertIsInstance(gp_segs, list)
        self.assertEqual(gp_segs[0], {"type": "custom_emoji", "custom_emoji_id": "5172834782823842584", "alternative_text": "✨"})
        self.assertIn(F("Hello, Sung <3"), "".join(s for s in gp_segs if isinstance(s, str)))
        gp_btn_blk = [b for b in gp_rich["blocks"] if b["type"] == "buttons"][0]
        self.assertEqual(gp_btn_blk["buttons"][0]["text"], F("Start in PM"))
        self.assertEqual(gp_btn_blk["buttons"][0]["url"], "https://t.me/Nobara_Xprobot?start=help")
        self.assertEqual(gp_btn_blk["buttons"][0]["style"], "primary")

        # All 24 premium emojis auto-upgrade in T() without double-wrapping existing <tg-emoji>
        self.assertGreaterEqual(len(config.PREMIUM_EMOJIS), 24)
        t_up = T("Hello ✨ ⚡ 👑")
        self.assertIn('<tg-emoji emoji-id="5172834782823842584">✨</tg-emoji>', t_up)
        self.assertIn('<tg-emoji emoji-id="6222259738944477212">⚡</tg-emoji>', t_up)
        self.assertIn('<tg-emoji emoji-id="6186180179707042232">👑</tg-emoji>', t_up)

        html_text, markup = panel.to_html_and_markup()
        self.assertIn("<blockquote>", html_text)
        self.assertIsNotNone(markup)
        flat = [btn for row in markup.inline_keyboard for btn in row]
        self.assertGreaterEqual(len(flat), 4)
        # Verify style & icon_custom_emoji_id serialize into Telegram Bot API dict
        first_dict = flat[0].to_dict()
        self.assertEqual(first_dict.get("style"), "primary")
        self.assertEqual(first_dict.get("icon_custom_emoji_id"), config.NAV_PREV_EMOJI_ID)

        # Verify fallback stripping removes icon_custom_emoji_id while preserving style
        stripped = strip_button_icons(markup)
        stripped_first = stripped.inline_keyboard[0][0].to_dict()
        self.assertNotIn("icon_custom_emoji_id", stripped_first)
        self.assertEqual(stripped_first.get("style"), "primary")
        self.assertNotIn("<tg-emoji", strip_custom_emojis(html_text))


class TestUnauthorizedWordlistAndMatcher(unittest.TestCase):
    def test_json_dataset_has_over_2000_entries(self):
        data = json.loads(config.UNAUTHORIZED_WORDS_FILE.read_text(encoding="utf-8"))
        self.assertGreaterEqual(data["total_count"], 2000)
        self.assertGreaterEqual(len(data["words"]), 2000)
        for cat in (
            "english_profanity",
            "hinglish_profanity",
            "hindi_devanagari",
            "nsfw_explicit_text",
            "scam_phishing_spam",
            "tos_illegal_fraud",
            "harassment_threats",
        ):
            self.assertIn(cat, data["categories"])
            self.assertGreater(len(data["categories"][cat]), 100)

    def test_matcher_hits_and_evasion_bypasses(self):
        wd = wordfilter.WORD_DB
        # Direct English & Hinglish & Hindi Devanagari
        self.assertIsNotNone(wd.match("what the fuck is this"))
        self.assertIsNotNone(wd.match("abe chutiya hai kya"))
        self.assertIsNotNone(wd.match("तू बहुत बड़ा कमीना है"))
        # Scam & ToS phrase
        self.assertIsNotNone(wd.match("join now for guaranteed profit and free bitcoin"))
        self.assertIsNotNone(wd.match("selling fresh cvv dumps and bank logs"))
        # Leetspeak + stretched letters + fancy bold-italic bypass!
        self.assertIsNotNone(wd.match("sh1t f@ck b1tch"))
        self.assertIsNotNone(wd.match("chuuuuutiyaaaaa"))
        self.assertIsNotNone(wd.match(F("madarchod")))
        self.assertIsNotNone(wd.match("f\u200bu\u200bc\u200bk you"))

    def test_matcher_no_false_positives_and_allowlist(self):
        wd = wordfilter.WORD_DB
        clean_samples = [
            "Good morning everyone! Welcome to our Python study group.",
            "This land is beautiful and the flash sale starts tomorrow.",
            "आज मौसम बहुत अच्छा है, सब लोग कैसे हैं?",
            "Please share the class notes from yesterday.",
            "Let's play chess or build a Telegram bot tonight!",
        ]
        for s in clean_samples:
            self.assertIsNone(wd.match(s), f"False positive on: {s}")

        # Allowlist override & custom words
        self.assertIsNone(wd.match("fuck", allow_words=["fuck"]))
        hit = wd.match("secretbadtoken here", custom_words=["secretbadtoken"])
        self.assertEqual(hit, ("secretbadtoken", "custom"))


class TestModulePureLogic(unittest.TestCase):
    def test_guardian_delays(self):
        self.assertEqual(guardian.MIN_DELAY, 1)
        self.assertEqual(guardian._parse_delay("10s"), 10)
        self.assertEqual(guardian._parse_delay("1m30s"), 90)
        self.assertEqual(guardian._parse_delay("5m"), 300)
        self.assertEqual(guardian._parse_delay("2h"), 7200)
        self.assertIsNone(guardian._parse_delay("invalid"))
        self.assertIn("10s", guardian._fmt_delay(10))
        self.assertIn("1m 30s", guardian._fmt_delay(90))
        self.assertIn("5 min", guardian._fmt_delay(300))
        self.assertIn("OFF", guardian._fmt_delay(0))

        # Verify member_has multi-right check used by _can_manage_guardian (Ban Users + Add Admins)
        from types import SimpleNamespace
        from telegram.constants import ChatMemberStatus
        from common import member_has

        adm_both = SimpleNamespace(
            status=ChatMemberStatus.ADMINISTRATOR,
            can_restrict_members=True,
            can_promote_members=True,
        )
        adm_only_ban = SimpleNamespace(
            status=ChatMemberStatus.ADMINISTRATOR,
            can_restrict_members=True,
            can_promote_members=False,
        )
        owner_m = SimpleNamespace(status=ChatMemberStatus.OWNER)
        self.assertTrue(member_has(adm_both, "restrict_members", "promote_members"))
        self.assertFalse(member_has(adm_only_ban, "restrict_members", "promote_members"))
        self.assertTrue(member_has(owner_m, "restrict_members", "promote_members"))

    def test_nsfw_pure_evaluation(self):
        thr = nsfw._thresholds("normal", sticker=False)
        res = nsfw._eval_dets(
            [{"class": "FEMALE_BREAST_EXPOSED", "score": 0.85, "box": [10, 10, 200, 200]}],
            (500, 500),
            thr,
        )
        self.assertEqual(res["level"], 2)
        self.assertEqual(nsfw._verdict([res], video=False), "nsfw")

        safe_res = nsfw._eval_dets(
            [{"class": "FACE_FEMALE", "score": 0.99, "box": [10, 10, 200, 200]}],
            (500, 500),
            thr,
        )
        self.assertEqual(safe_res["level"], 0)
        self.assertEqual(nsfw._verdict([safe_res], video=False), "safe")

    def test_defender_patterns(self):
        self.assertEqual(defender._parse_duration("15m"), 900)
        self.assertEqual(defender._parse_duration("2d"), 172800)
        self.assertTrue(defender._INVITE_RE.search("Join https://t.me/+AbCdEf123"))
        self.assertTrue(defender._LINK_RE.search("visit example.com now"))

    def test_ptb_application_builds_all_handlers(self):
        app = bot_main.build_application(token="123456:TEST_TOKEN_DO_NOT_CONNECT")
        # Verify all strictly disjoint watcher handler groups are populated
        for grp in (
            config.ANTIFLOOD_GROUP,
            config.REQUEST_VERIFY_START_GROUP,
            config.FILTERS_GROUP,
            config.NIGHTMODE_GROUP,
            config.PANEL_GROUP,
            0,
            config.GLOBAL_ACTION_WATCHER_GROUP,
            config.GUARDIAN_GROUP,
            config.WORDFILTER_GROUP,
            config.DEFENDER_GROUP,
            config.LOCKS_GROUP,
            config.NSFW_GROUP,
            config.WELCOME_GROUP,
            config.ANNOUNCEMENTS_GROUP,
            config.WORDSEEK_GROUP,
            config.REQUEST_JOIN_GROUP,
            config.REQUEST_DM_GROUP,
            config.INSTAGRAM_GROUP,
            config.DM_FORWARD_GROUP,
            config.LOGCHANNEL_POST_GROUP,
            config.LOGCHANNEL_FWD_GROUP,
            config.TRACKER_GROUP,
            config.LOGCHANNEL_EVENT_GROUP,
            config.CLEANCMD_GROUP,
        ):
            self.assertIn(grp, app.handlers, f"Missing handler group {grp}")
            self.assertGreater(len(app.handlers[grp]), 0)

    def test_private_effect_source_panel_replies_fonts_and_ported_modules(self):
        # 1. message_effect_id only attached for private chats (chat_id > 0)
        self.assertEqual(private_effect_kwargs(123456), {"message_effect_id": "5159385139981059251"})
        self.assertEqual(private_effect_kwargs(-100123456), {})

        # 2. source_code Rich Panel
        src_html, src_kb = panels.source_code_panel().to_html_and_markup()
        self.assertIn("Nobara", src_html)
        self.assertIn("MakiZeninXrobot", src_html)
        self.assertIn("Mikasa_Xprobot", src_html)
        self.assertIn("https://github.com/Eldian-Network/Nobara", src_html)
        self.assertIsNotNone(src_kb)

        # 3. Interactive replies pool
        for cat in ("me_admin_required", "user_owner", "ban_success", "couple_not_enough", "wordfilter"):
            self.assertTrue(len(replies.pick(cat)) > 0)

        # 4. Fonts module (39 styles + 2 keyboard pages)
        self.assertEqual(len(fonts.STYLES), 39)
        self.assertNotEqual(fonts.Fonts.gothic("Hello"), "Hello")
        self.assertNotEqual(fonts.Fonts.smallcap("hello"), "hello")
        self.assertEqual(len(fonts._page1_kb().inline_keyboard), 8)
        self.assertEqual(len(fonts._page2_kb().inline_keyboard), 7)

        # 5. Role hierarchy
        roleassign.ensure_owner_is_hokage()
        self.assertEqual(roleassign.get_hierarchy_level(config.BOT_OWNER_ID), 0)
        self.assertTrue(roleassign.is_hokage(config.BOT_OWNER_ID))
        self.assertEqual(roleassign.get_allowed_roles(config.BOT_OWNER_ID), ["Hokage", "Jonin", "Chunin", "Genin"])

        # 6. Uploader accepts only images for /tgm
        class _FakePhoto:
            file_id = "photo123"
        class _FakeMsgPhoto:
            photo = [_FakePhoto()]
            document = None
        class _FakeDocVideo:
            mime_type = "video/mp4"
            file_id = "vid123"
            file_name = "clip.mp4"
        class _FakeMsgVideo:
            photo = []
            document = _FakeDocVideo()
        self.assertEqual(uploader._extract_image_file(_FakeMsgPhoto())[0], "photo123")
        self.assertIsNone(uploader._extract_image_file(_FakeMsgVideo())[0])

        # 7. Announcements Rich Panel
        ann_html, ann_kb = announcements._announcement_panel(-1001, True).to_html_and_markup()
        self.assertEqual(ann_kb.inline_keyboard[0][0].callback_data, "ann:off:-1001")

        # 8. Hidden staff commands stay hidden
        self.assertEqual(snipe.COMMANDS, [])
        self.assertEqual(len(fun.COMMAND_TO_CATEGORY), 25)

        # 9. No hardcoded ANON_ADMIN_ID in config + new config keys loaded
        self.assertFalse(hasattr(config, "ANON_ADMIN_ID"))
        for key in ("API_ID", "API_HASH", "SESSION_STRING", "STRING2", "OPENAI_KEY", "PASTEBIN_API", "IMGBB_API_KEY", "SPOTIFY_CLIENT_ID"):
            self.assertTrue(hasattr(config, key), f"Missing config.{key}")

        # 10. Anonymous Admin Rich Panel verification builder & VerifiedUpdateProxy
        v_html, v_kb = anonverify.build_verify_panel("tok123", ".ban", required_right="restrict_members").to_html_and_markup()
        self.assertIn(F("Ban / Restrict Users"), v_html)
        self.assertEqual(v_kb.inline_keyboard[0][0].callback_data, "anonv:ok:tok123")
        self.assertEqual(v_kb.inline_keyboard[0][0].to_dict().get("style"), "success")
        self.assertEqual(v_kb.inline_keyboard[0][1].callback_data, "anonv:cancel:tok123")
        self.assertEqual(v_kb.inline_keyboard[0][1].to_dict().get("style"), "danger")

        class _FakeChat:
            id = -100555
        class _FakeMsg:
            sender_chat = _FakeChat()
            from_user = None
            text = ".ban @spammer"
        class _FakeUpdate:
            effective_chat = _FakeChat()
            effective_message = _FakeMsg()
            effective_user = None
        class _RealAdmin:
            id = 555111
            first_name = "RealAdmin"

        proxied = anonverify.VerifiedUpdateProxy(_FakeUpdate(), _RealAdmin())
        self.assertEqual(proxied.effective_user.id, 555111)
        self.assertIsNone(proxied.effective_message.sender_chat)
        self.assertEqual(proxied.effective_message.from_user.id, 555111)

    def test_ttl_cache_and_resilience_flood_guard(self):
        c = TTLCache(maxsize=3, ttl=5.0)
        c["a"] = 1
        c["b"] = 2
        c["c"] = 3
        c["d"] = 4  # evicts 'a'
        self.assertNotIn("a", c)
        self.assertEqual(c["d"], 4)

        throttle = resilience.CommandThrottle(max_burst=3, window_secs=5.0)
        self.assertTrue(throttle.allow(777))
        self.assertTrue(throttle.allow(777))
        self.assertTrue(throttle.allow(777))
        self.assertFalse(throttle.allow(777))
        self.assertEqual(throttle.blocked_count, 1)

        rstats = resilience.get_resilience_stats()
        self.assertIn("flood_waits", rstats)
        self.assertIn("shed", rstats)

    def test_new_modules_pure_logic(self):
        # Antiflood durations
        self.assertEqual(antiflood.parse_duration("1h30m"), 5400)
        self.assertEqual(antiflood.fmt_secs(5400), "1h 30m")

        # Locks 34 locktypes + RTL + link classification + Rich Panel
        self.assertEqual(len(locks.LOCKTYPES), 34)
        self.assertTrue(locks._has_rtl("مرحبا بكم"))
        self.assertFalse(locks._has_rtl("Hello world"))
        self.assertEqual(locks._classify_link("https://t.me/+abc123", None), "invitelink")
        self.assertEqual(locks._classify_link("https://t.me/my_helper_bot", None), "botlink")
        self.assertEqual(locks._classify_link("https://example.com", None), "url")
        lt_html, lt_kb = locks.build_locktypes_panel(show_back=True).to_html_and_markup()
        self.assertIn("34", lt_html)
        self.assertGreater(len(lt_kb.inline_keyboard), 10)

        # Rose-style button parser (filters + welcome)
        cleaned, rows = parse_button_rows(
            "Hello!\n[Join](buttonurl://https://t.me/test:primary)\n[Rules](buttonurl://https://example.com:same:danger)"
        )
        self.assertEqual(cleaned, "Hello!")
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(rows[0]), 2)
        self.assertEqual(rows[0][0]["style"], "primary")
        self.assertEqual(rows[0][1]["style"], "danger")

        # Nightmode IST window check
        from datetime import datetime
        self.assertTrue(nightmode.is_night(datetime(2026, 1, 1, 2, 0, tzinfo=nightmode.IST)))
        self.assertFalse(nightmode.is_night(datetime(2026, 1, 1, 14, 0, tzinfo=nightmode.IST)))

        # Purge chunking
        self.assertEqual(len(list(purge.divide_chunks(list(range(250)), 100))), 3)

        # Hidden commands stay hidden
        self.assertEqual(startlogs.COMMANDS, [])
        self.assertEqual(broadcast.COMMANDS, [])
        self.assertIn("log channel", config.MODULE_EMOJI)

        # WordSeek game logic, Rich Table leaderboard & words.py API
        self.assertEqual(wordseek.get_guess_result("apple", "apple"), "🟩🟩🟩🟩🟩")
        self.assertEqual(wordseek.get_guess_result("pleap", "apple"), "🟨🟨🟨🟨🟨")
        self.assertEqual(wordseek.get_guess_result("zzzzz", "apple"), "🟥🟥🟥🟥🟥")
        self.assertEqual(wordseek.calculate_points(5, 1), 20)
        self.assertEqual(wordseek.calculate_points(30, 5), 1)
        self.assertNotEqual(wordseek.to_math_bold("APPLE"), "APPLE")
        kb = wordseek._lb_keyboard("chat", 5, "all")
        self.assertEqual(len(kb.inline_keyboard), 2)
        self.assertEqual(kb.inline_keyboard[0][1].to_dict().get("icon_custom_emoji_id"), wordseek.LB_EMOJI_ID)
        card = wordseek._lb_rich_card([{"user_id": 1, "name": "Alice", "score": 120}], "chat", 5, "all")
        self.assertEqual(card["blocks"][1]["type"], "table")
        self.assertTrue(callable(words.is_valid_word))
        self.assertTrue(callable(words.is_near_word))
        self.assertIn("wordseek", [k for k, *_ in panels.HELP_SECTIONS])

        # All protection filters default OFF when chat has no saved config + Delete(ON/OFF) + Action(none/warn/mute/ban)
        wf_html, wf_kb = wordfilter._status_panel(-1001, {}).to_html_and_markup()
        self.assertIn(F("OFF"), wf_html)
        self.assertEqual(wf_kb.inline_keyboard[0][0].to_dict().get("style"), "success")
        self.assertEqual(wf_kb.inline_keyboard[0][1].callback_data, "wf:del:-1001")
        self.assertEqual(wf_kb.inline_keyboard[1][1].callback_data, "wf:act:-1001:warn")
        self.assertEqual(wordfilter._wf_settings({"wf_delete": False, "wf_action": "ban"}), (False, "ban"))

        nsfw_html, nsfw_kb = nsfw._nsfw_status_panel(-1001, {}).to_html_and_markup()
        self.assertIn(F("OFF"), nsfw_html)
        self.assertEqual(nsfw_kb.inline_keyboard[0][1].callback_data, "nsfw:deltog:-1001")
        self.assertEqual(nsfw_kb.inline_keyboard[2][1].callback_data, "nsfw:act:-1001:warn")
        self.assertEqual(nsfw_kb.inline_keyboard[3][0].callback_data, "nsfw:act:-1001:mute")
        self.assertEqual(nsfw_kb.inline_keyboard[3][1].callback_data, "nsfw:act:-1001:ban")
        self.assertEqual(nsfw._nsfw_action_settings({"nsfw_delete": False, "nsfw_action": "mute"}), (False, "mute"))

        guard_html, _ = guardian._guard_status_panel(-1001, {}).to_html_and_markup()
        self.assertIn(F("OFF"), guard_html)

        # Owner Rich Panel & tg:// URL button sanitization
        own_html, own_kb = panels.owner_panel().to_html_and_markup()
        self.assertIn("tg://user?id=", own_html)
        self.assertIsNotNone(own_kb)
        bad_kb = rp.RichPanel(blocks=[rp.row(rp.btn("Owner", url="tg://user?id=123"))]).to_html_and_markup()[1]
        san = rp._sanitize_markup(bad_kb, drop_tg_user_urls=True)
        self.assertIsNone(san.inline_keyboard[0][0].url)
        self.assertEqual(san.inline_keyboard[0][0].callback_data, "ui:owner")

        # Auto-restore legacy DB defaults ON even if an older .env had AUTO_MIGRATE_NOBARA=0
        import database as dbase
        self.assertTrue(config.AUTO_RESTORE_LEGACY)
        self.assertEqual(dbase._extract_int_id({"_id": 12345}, ("user_id", "id", "_id")), 12345)
        self.assertEqual(dbase._extract_int_id({"chat_id": "-100999"}, ("chat_id", "_id")), -100999)
        self.assertIsNone(dbase._extract_int_id({"_id": "not-a-number"}, ("user_id", "_id")))

        # Join-request Rich Table card + inline keyboard + help entry
        from types import SimpleNamespace
        fake_req_u = SimpleNamespace(full_name="Eren Yeager", id=4242, username="eren")
        fake_adm = SimpleNamespace(full_name="Mikasa", id=9999)
        rq_card = request_mod._request_panel(fake_req_u, use_emoji=True)
        self.assertEqual(rq_card["blocks"][1]["type"], "table")
        self.assertEqual(len(rq_card["blocks"][1]["cells"]), 3)
        rq_kb = request_mod._request_keyboard(4242)
        self.assertEqual(rq_kb.inline_keyboard[0][0].callback_data, "rq:a:4242")
        self.assertEqual(rq_kb.inline_keyboard[0][1].callback_data, "rq:d:4242")
        res_card = request_mod._result_panel("Eren Yeager", 4242, "eren", True, fake_adm, True)
        self.assertEqual(res_card["blocks"][0]["text"][0]["custom_emoji_id"], request_mod.ACCEPTED_EMOJI_ID)
        self.assertIn("request", [k for k, *_ in panels.HELP_SECTIONS])

        # Nobara /sendpost interactive Rich Panel update post
        fake_ctx2 = SimpleNamespace(application=SimpleNamespace(bot_data={"me": SimpleNamespace(username="Nobara_Xprobot")}))
        main_upd = updatepost.build_update_main_panel(fake_ctx2).to_rich_payload()
        btn_blocks = [b for b in main_upd["blocks"] if b["type"] == "buttons"]
        self.assertEqual(len(btn_blocks), 4)  # 3 rows of 2 major updates + 1 action row
        for key in updatepost.UPDATE_SECTIONS:
            det = updatepost.build_update_detail_panel(fake_ctx2, key).to_rich_payload()
            self.assertEqual(det["blocks"][0]["type"], "blockquote")
        self.assertEqual(updatepost.COMMANDS, [])

        # Backup one-go mongodump + MTProto 2 GB capability + /start reaction & animation + fun APIs
        self.assertEqual(fun.BASE_URL, "https://api.waifu.pics")
        self.assertEqual(fun.NEKOSBEST_API, "https://nekos.best/api/v2/")
        self.assertEqual(fun.OTAKUGIFS_API, "https://api.otakugifs.xyz/gif?reaction=")
        self.assertIn("cuddle", fun.TARGETED)
        self.assertIn("bonk", fun.TARGETED)
        self.assertIn("smile", fun.SOLO)
        self.assertTrue(config.FORWARD_DM_TO_OWNER)
        self.assertLessEqual(backup.MAX_UPLOAD_BYTES, 50 * 1024 * 1024)
        self.assertEqual(backup.MTPROTO_MAX_BYTES, 2000 * 1024 * 1024)
        self.assertTrue(backup._is_backup_filename("Nobara_12345.archive.gz"))
        self.assertTrue(backup._is_backup_filename("Nobara_12345.zip"))
        self.assertFalse(backup._is_backup_filename("notes.txt"))
        self.assertEqual(panels.START_REACTION_EMOJI, "🍓")
        self.assertEqual(panels.START_GREET_EMOJI_ID, "5219672809936006424")
        self.assertEqual(
            [eid for eid, _ in panels.START_SEQUENCE_EMOJIS],
            ["6170217276621465566", "5260567255145539253", "5411439857002113489"],
        )
        self.assertEqual(panels.START_EMOJI_DELAY, 0.5)
        # Backup auto-split + Stickers/Memify + Quotly + Instagram OneGrab 6-key daily quota pool
        import tempfile, os
        from PIL import Image
        with tempfile.TemporaryDirectory() as td:
            big = os.path.join(td, "test.archive.gz")
            with open(big, "wb") as f:
                f.write(b"A" * 250)
            parts = backup._split_file(big, chunk_size=100)
            self.assertEqual(len(parts), 3)
            self.assertEqual(sum(os.path.getsize(p) for p in parts), 250)

            # Stickers: resize_image_for_sticker & memify_image_sync
            raw_img = os.path.join(td, "sample.jpg")
            Image.new("RGB", (800, 400), (120, 80, 200)).save(raw_img, "JPEG")
            st_png = stickers.resize_image_for_sticker(raw_img, td)
            with Image.open(st_png) as out_im:
                self.assertEqual(max(out_im.size), 512)
                self.assertEqual(out_im.mode, "RGBA")
            mmf_webp = stickers.memify_image_sync(raw_img, "Top Text;Bottom Text", "black", td)
            self.assertTrue(mmf_webp.endswith(".webp"))
            self.assertGreater(os.path.getsize(mmf_webp), 100)
            self.assertEqual(stickers._extract_emojis("hello 🔥 ✨ test"), ["🔥", "✨"])

            # Quotly: payload formatting + 3 fallback APIs
            self.assertEqual(len(quotly.FALLBACK_APIS), 3)
            fake_qmsg = SimpleNamespace(
                from_user=SimpleNamespace(id=77, first_name="Nobara", last_name=None, username="nobara"),
                sender_chat=None,
                forward_origin=None,
                entities=[],
                text="Hello quote!",
                caption=None,
                chat=SimpleNamespace(id=-1001),
            )
            q_dict = quotly._format_quote_message(fake_qmsg, custom_text="Custom!", style_options={"bold": True})
            self.assertEqual(q_dict["text"], "Custom!")
            self.assertTrue(q_dict["bold"])
            self.assertEqual(q_dict["from"]["id"], 77)

            # Instagram: 6 OneGrab keys, 200 req/day quota rotation, and branded caption
            self.assertEqual(len(config.ONEGRAB_API_KEYS), 6)
            pool = instagram.OneGrabKeyPool(["k1", "k2"], daily_limit=2, state_file=os.path.join(td, "q.json"))
            self.assertEqual(pool.acquire()[1], "k1")
            self.assertEqual(pool.acquire()[1], "k2")
            pool.mark_exhausted("k1")
            self.assertEqual(pool.acquire()[1], "k2")
            self.assertIsNone(pool.acquire())
            self.assertEqual(pool.summary()["remaining"], 0)
            cap = instagram.build_ig_caption("Nobara_Xprobot")
            self.assertIn('<tg-emoji emoji-id="5220046725493828505">', cap)
            self.assertIn("@Nobara_Xprobot", cap)
            self.assertIn(F("By"), cap)
            # Ensure OneGrab {"cdnurl": ..., "url": "<original_ig_url>"} returns ONLY the single cdnurl
            self.assertEqual(
                instagram._extract_media_urls(
                    {"cdnurl": "https://cdn.example.com/reel.mp4", "url": "https://www.instagram.com/share/_qJKpwm2a"}
                ),
                ["https://cdn.example.com/reel.mp4"],
            )
            self.assertIsNotNone(instagram.IG_MEDIA_URL_RE.search("watch https://www.instagram.com/reel/C8abc123/ now"))
            self.assertIsNotNone(instagram.IG_MEDIA_URL_RE.search("https://instagram.com/p/XYZ999/?igsh=1"))
            self.assertIsNone(instagram.IG_MEDIA_URL_RE.search("follow https://instagram.com/username"))
            ig_html, ig_kb = instagram.build_ig_detect_panel("ab12cd34", "https://www.instagram.com/reel/C8abc123/").to_html_and_markup()
            self.assertIn(F("Instagram Reel Detected"), ig_html)
            self.assertIn(F("Downloadable"), ig_html)
            self.assertEqual(ig_kb.inline_keyboard[0][0].callback_data, "igdl:go:ab12cd34")
            self.assertEqual(ig_kb.inline_keyboard[0][0].to_dict().get("style"), "success")
            self.assertEqual(ig_kb.inline_keyboard[0][1].callback_data, "igdl:close:ab12cd34")
            help_keys = {k for k, *_ in panels.HELP_SECTIONS}
            for mod_key in ("stickers", "quotly", "instagram"):
                self.assertIn(mod_key, help_keys)


class TestResilienceAsync(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limiter_retries_floodwait_and_sheds_overload(self):
        from telegram.error import RetryAfter, TimedOut

        rl = resilience.MaxTierRateLimiter(
            overall_rate=1000.0,
            overall_burst=1000.0,
            group_rate_per_min=6000.0,
            max_retries=2,
            max_inflight_queue=1,
        )
        calls = 0

        async def flaky_send():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RetryAfter(0.05)
            return "delivered"

        result = await rl.process_request(
            flaky_send, (), {}, "sendMessage", {"chat_id": -1001234}, None
        )
        self.assertEqual(result, "delivered")
        self.assertEqual(rl.stats["flood_waits"], 1)
        self.assertEqual(rl.stats["retries"], 1)

        # Simulate saturated inflight queue -> low-priority endpoint is load-shed
        rl._inflight = 1
        with self.assertRaises(TimedOut):
            await rl.process_request(
                flaky_send, (), {}, "sendChatAction", {"chat_id": -1001234}, None
            )
        self.assertEqual(rl.stats["shed_overload"], 1)

        # BadRequest subclasses NetworkError in PTB and must NEVER be retried
        from telegram.error import BadRequest
        rl._inflight = 0
        bad_calls = 0

        async def bad_send():
            nonlocal bad_calls
            bad_calls += 1
            raise BadRequest("Button_user_invalid")

        with self.assertRaises(BadRequest):
            await rl.process_request(
                bad_send, (), {}, "sendMessage", {"chat_id": 12345}, None
            )
        self.assertEqual(bad_calls, 1)

    async def test_broadcast_pacer_flood_wave_dedupe_and_ramp(self):
        import time
        pacer = broadcast._BroadcastPacer(start_rate=10.0, max_rate=14.0)
        # 5 simultaneous 429s within <5s must count as ONE backoff wave, obey full wait (not capped at 120s), and lower ceiling
        for _ in range(5):
            await pacer.on_flood(500.0)
        self.assertEqual(pacer.flood_events, 1)
        self.assertGreater(pacer.pause_until - time.monotonic(), 495.0)
        self.assertLessEqual(pacer.max_rate, 8.5)
        self.assertTrue(pacer._need_probe)
        # Simulate pause cleared -> 1st worker gets single-probe token; 200 clean sends ramp gently up to new ceiling
        pacer.pause_until = 0.0
        ok, is_probe = await pacer.acquire()
        self.assertTrue(ok)
        self.assertTrue(is_probe)
        rate_before = pacer.rate
        for _ in range(200):
            await pacer.on_success()
        self.assertFalse(pacer._need_probe)
        self.assertGreater(pacer.rate, rate_before)
        self.assertLessEqual(pacer.rate, pacer.max_rate)

    def test_broadcast_and_stats_modules(self):
        # Broadcast must stay hidden from help/menu, default to forward (with tag), have Rich Panel scope selector & AIMD pacer
        self.assertEqual(broadcast.COMMANDS, [])
        self.assertIn(config.BOT_OWNER_ID, broadcast.BROADCAST_OWNER_IDS)
        self.assertFalse(broadcast.USE_COPY)
        self.assertGreaterEqual(broadcast.CONCURRENCY, 12)
        self.assertLessEqual(broadcast.BROADCAST_RATE, 12.0)
        self.assertGreaterEqual(broadcast.PROGRESS_INTERVAL, 15.0)
        self.assertIsInstance(rp._EDIT_COOLDOWN, dict)

        sel_html, sel_kb = broadcast._select_scope_panel("tok1", 120, 5000).to_html_and_markup()
        self.assertIn("120", sel_html)
        self.assertIn("5,000", sel_html)
        self.assertEqual(sel_kb.inline_keyboard[0][0].callback_data, "bcast:go:tok1:groups")
        self.assertEqual(sel_kb.inline_keyboard[0][1].callback_data, "bcast:go:tok1:users")
        self.assertEqual(sel_kb.inline_keyboard[1][0].callback_data, "bcast:go:tok1:all")
        self.assertEqual(sel_kb.inline_keyboard[2][0].callback_data, "bcast:abort:tok1")

        class _FakeUser:
            id = 42
            first_name = "Alice <Admin>"

        m_obj = mention(_FakeUser())
        self.assertIn("tg://user?id=42", m_obj)
        self.assertEqual(esc("<b>&"), "&lt;b&gt;&amp;")

        prog_html, prog_kb = broadcast._progress_panel(50, 200, 48, 2, 1).to_html_and_markup()
        self.assertIn("50/200", prog_html)
        self.assertIn("/stopbcast", prog_html)
        self.assertIsNotNone(prog_kb)
        self.assertEqual(prog_kb.inline_keyboard[0][0].callback_data, "bcast:cancel")

        # Verify _trigger_stop sets cancel flag & stop_event immediately
        import asyncio
        from types import SimpleNamespace
        ev = asyncio.Event()
        fake_app = SimpleNamespace(bot_data={"broadcast_running": True, "broadcast_stop_event": ev})
        self.assertTrue(broadcast._trigger_stop(fake_app))
        self.assertTrue(fake_app.bot_data["broadcast_cancel"])
        self.assertTrue(ev.is_set())
        self.assertFalse(broadcast._trigger_stop(SimpleNamespace(bot_data={})))

        fin_html, fin_kb = broadcast._final_panel(_FakeUser(), 200, 200, 195, 5, 3, removed_total=3).to_html_and_markup()
        self.assertIn("195", fin_html)
        self.assertIn("3", fin_html)
        self.assertIsNotNone(fin_kb)

        self.assertEqual(stats.COMMANDS[0][0], "stats")
        self.assertGreater(stats._memory_mb(), 0.0)
        self.assertTrue(stats._uptime_str().endswith("s"))

    def test_admin_promote_demote_rich_panels(self):
        info = {
            "chat_id": -100123456,
            "target_id": 999,
            "target_name": "Eldian Bots",
            "by_id": 111,
            "by_name": "Owner",
            "title": "Moderator",
            "page": 0,
            "rights": dict(admin.DEFAULT_SELECTED_RIGHTS),
        }
        tok = admin._new_token(info)

        # Verify all 3 pages of the 2x2 selector panel (4 rights/page = 12 total)
        self.assertEqual(len(admin.RIGHT_PAGES), 3)
        self.assertEqual(len(admin.ALL_RIGHT_KEYS), 12)

        html_txt, kb = admin._select_rights_panel(tok, info).to_html_and_markup()
        self.assertIn("1/3", html_txt)
        self.assertIsNotNone(kb)
        # 2 rows of rights (2x2) + Previous/Next row + Confirm/Cancel row = 4 rows
        self.assertEqual(len(kb.inline_keyboard), 4)
        self.assertEqual(kb.inline_keyboard[0][0].to_dict().get("style"), "danger")   # Change Info OFF
        self.assertEqual(kb.inline_keyboard[0][1].to_dict().get("style"), "success")  # Delete Msgs ON
        self.assertEqual(kb.inline_keyboard[1][0].to_dict().get("style"), "success")  # Invite Users ON
        self.assertEqual(kb.inline_keyboard[1][1].to_dict().get("style"), "danger")   # Ban Users OFF
        self.assertEqual(kb.inline_keyboard[2][0].to_dict().get("style"), "primary")  # Previous
        self.assertEqual(kb.inline_keyboard[2][1].to_dict().get("style"), "primary")  # Next
        self.assertEqual(kb.inline_keyboard[3][0].to_dict().get("style"), "success")  # Confirm
        self.assertEqual(kb.inline_keyboard[3][1].to_dict().get("style"), "danger")   # Cancel

        # Page 3/3 (Stories + Topics)
        info["page"] = 2
        p3_html, p3_kb = admin._select_rights_panel(tok, info).to_html_and_markup()
        self.assertIn("3/3", p3_html)
        self.assertEqual(p3_kb.inline_keyboard[0][0].callback_data, f"adm:tog:{tok}:can_manage_topics")

        # Promoted & Demoted panels
        prom_html, prom_kb = admin._promoted_panel(tok, info).to_html_and_markup()
        self.assertIn("Moderator", prom_html)
        self.assertEqual(prom_kb.inline_keyboard[0][0].callback_data, f"adm:edit:{tok}")
        self.assertEqual(prom_kb.inline_keyboard[0][1].callback_data, f"adm:demote:{tok}")

        dem_html, dem_kb = admin._demoted_panel(tok, info, 111, "Owner").to_html_and_markup()
        self.assertIn("999", dem_html)
        self.assertEqual(dem_kb.inline_keyboard[0][0].callback_data, f"adm:repromote:{tok}")

        # Verify capping rights to bot capabilities
        class _LimitedBot:
            status = "administrator"
            can_delete_messages = True
            can_restrict_members = False
            can_invite_users = True
            can_pin_messages = False
            can_change_info = False
            can_manage_video_chats = False
            can_promote_members = True
            can_manage_topics = False
            can_post_stories = False
            can_edit_stories = False
            can_delete_stories = False

        capped = admin._cap_rights_to_bot(admin.FULL_PROMOTE_RIGHTS, _LimitedBot())
        self.assertTrue(capped["can_delete_messages"])
        self.assertFalse(capped["can_restrict_members"])
        self.assertFalse(capped["can_manage_topics"])


if __name__ == "__main__":
    unittest.main()
