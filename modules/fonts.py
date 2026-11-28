"""Interactive Font Styler (/font, /fonts, /style) with 39 Unicode font styles & 2-page Rich Panel."""
from __future__ import annotations

from telegram import InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

import config
from cache import TTLCache
from common import B, T, dual_command, esc, say

HELP_TXT = (
    "<b>🔤 Font Styler (39 Styles)</b>\n\n"
    "• <code>/font &lt;text&gt;</code> (or <code>/fonts &lt;text&gt;</code>) — style your text interactively across 39 fonts.\n"
    "• <code>/style &lt;font_name&gt; &lt;text&gt;</code> — apply a font directly (e.g. <code>/style gothic Hello</code>)."
)

COMMANDS = [
    ("font", "Convert text into 39 Unicode font styles"),
    ("fonts", "Alias for /font"),
    ("style", "Apply a specific font style to text"),
]

_SOURCE_TEXT_CACHE = TTLCache(maxsize=10000, ttl=3600.0)


class Fonts:
    @staticmethod
    def _map(text: str, style: dict[str, str]) -> str:
        for i, j in style.items():
            text = text.replace(i, j)
        return text

    @staticmethod
    def typewriter(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def outline(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        dst = "𝕒𝕓𝕔𝕕𝕖𝕗𝕘𝕙𝕚𝕛𝕜𝕝𝕞𝕟𝕠𝕡𝕢𝕣𝕤𝕥𝕦𝕧𝕨𝕩𝕪𝕫𝔸𝔹ℂ𝔻𝔼𝔽𝔾ℍ𝕀𝕁𝕂𝕃𝕄ℕ𝕆ℙℚℝ𝕊𝕋𝕌𝕍𝕎𝕏𝕐ℤ𝟘𝟙𝟚𝟛𝟜𝟝𝟞𝟟𝟠𝟡"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def serief(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        dst = "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def bold_cool(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝒂𝒃𝒄𝒅𝒆𝒇𝒈𝒉𝒊𝒋𝒌𝒍𝒎𝒏𝒐𝒑𝒒𝒓𝒔𝒕𝒖𝒗𝒘𝒙𝒚𝒛𝑨𝑩𝑪𝑫𝑬𝑭𝑮𝑯𝑰𝑱𝑲𝑳𝑴𝑵𝑶𝑷𝑸𝑹𝑺𝑻𝑼𝑽𝑾𝑿𝒀𝒁"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def cool(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝑎𝑏𝑐𝑑𝑒𝑓𝑔ℎ𝑖𝑗𝑘𝑙𝑚𝑛𝑜𝑝𝑞𝑟𝑠𝑡𝑢𝑣𝑤𝑥𝑦𝑧𝐴𝐵𝐶𝐷𝐸𝐹𝐺𝐻𝐼𝐽𝐾𝐿𝑀𝑁𝑂𝑃𝑄𝑅𝑆𝑇𝑈𝑉𝑊𝑋𝑌𝑍"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def smallcap(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyz0123456789"
        dst = "ᴀʙᴄᴅᴇғɢʜɪJᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def script(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝒶𝒷𝒸𝒹ℯ𝒻ℊ𝒽𝒾𝒿𝓀𝓁𝓂𝓃ℴ𝓅𝓆𝓇𝓈𝓉𝓊𝓋𝓌𝓍𝓎𝓏𝒜ℬ𝒞𝒟ℰℱ𝒢ℋℐ𝒥𝒦ℒℳ𝒩𝒪𝒫𝒬ℛ𝒮𝒯𝒰𝒱𝒲𝒳𝒴𝒵"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def bold_script(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝓪𝓫𝓬𝓭𝓮𝓯𝓰𝓱𝓲𝓳𝓴𝓵𝓶𝓷𝓸𝓹𝓺𝓻𝓼𝓽𝓾𝓿𝔀𝔁𝔂𝔃𝓐𝓑𝓒𝓓𝓔𝓕𝓖𝓗𝓘𝓙𝓚𝓛𝓜𝓝𝓞𝓟𝓠𝓡𝓢𝓣𝓤𝓥𝓦𝓧𝓨𝓩"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def tiny(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyz"
        dst = "ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖᵠʳˢᵗᵘᵛʷˣʸᶻ"
        m = dict(zip(src, dst))
        m.update(dict(zip(src.upper(), dst)))
        return Fonts._map(text, m)

    @staticmethod
    def comic(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyz"
        dst = "ᗩᗷᑕᗪᗴᖴᘜᕼIᒍKᒪᗰᑎOᑭᑫᖇՏTᑌᐯᗯ᙭Yᘔ"
        m = dict(zip(src, dst))
        m.update(dict(zip(src.upper(), dst)))
        return Fonts._map(text, m)

    @staticmethod
    def san(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        dst = "𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def slant_san(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝙖𝙗𝙘𝙙𝙚𝙛𝙜𝙝𝙞𝙟𝙠𝙡𝙢𝙣𝙤𝙥𝙦𝙧𝙨𝙩𝙪𝙫𝙬𝙭𝙮𝙯𝘼𝘽𝘾𝘿𝙀𝙁𝙂𝙃𝙄𝙅𝙆𝙇𝙈𝙉𝙊𝙋𝙌𝙍𝙎𝙏𝙐𝙑𝙒𝙓𝙔𝙕"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def slant(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝘢𝘣𝘤𝘥𝘦𝘧𝘨𝘩𝘪𝘫𝘬𝘭𝘮𝘯𝘰𝘱𝘲𝘳𝘴𝘵𝘶𝘷𝘸𝘹𝘺𝘻𝘈𝘉𝘊𝘋𝘌𝘍𝘎𝘏𝘐𝘑𝘒𝘓𝘔𝘕𝘖𝘗𝘘𝘙𝘚𝘛𝘜𝘝𝘞𝘟𝘠𝘡"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def sim(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝖺𝖻𝖼𝖽𝖾𝖿𝗀𝗁𝗂𝗃𝗄𝗅𝗆𝗇𝗈𝗉𝗊𝗋𝗌𝗍𝗎𝗏𝗐𝗑𝗒𝗓𝖠𝖡𝖢𝖣𝖤𝖥𝖦𝖧𝖨𝖩𝖪𝖫𝖬𝖭𝖮𝖯𝖰𝖱𝖲𝖳𝖴𝖵𝖶𝖷𝖸𝖹"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def circles(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyz0123456789"
        dst = ["Ⓐ︎","Ⓑ︎","Ⓒ︎","Ⓓ︎","Ⓔ︎","Ⓕ︎","Ⓖ︎","Ⓗ︎","Ⓘ︎","Ⓙ︎","Ⓚ︎","Ⓛ︎","Ⓜ︎","Ⓝ︎","Ⓞ︎","Ⓟ︎","Ⓠ︎","Ⓡ︎","Ⓢ︎","Ⓣ︎","Ⓤ︎","Ⓥ︎","Ⓦ︎","Ⓧ︎","Ⓨ︎","Ⓩ︎","⓪","①","②","③","④","⑤","⑥","⑦","⑧","⑨"]
        m = dict(zip(src, dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst[:26])))
        return Fonts._map(text, m)

    @staticmethod
    def dark_circle(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyz0123456789"
        dst = ["🅐︎","🅑︎","🅒︎","🅓︎","🅔︎","🅕︎","🅖︎","🅗︎","🅘︎","🅙︎","🅚︎","🅛︎","🅜︎","🅝︎","🅞︎","🅟︎","🅠︎","🅡︎","🅢︎","🅣︎","🅤︎","🅥︎","🅦︎","🅧︎","🅨︎","🅩︎","⓿","➊","➋","➌","➍","➎","➏","➐","➑","➒"]
        m = dict(zip(src, dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst[:26])))
        return Fonts._map(text, m)

    @staticmethod
    def gothic(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝔞𝔟𝔠𝔡𝔢𝔣𝔤𝔥𝔦𝔧𝔨𝔩𝔪𝔫𝔬𝔭𝔮𝔯𝔰𝔱𝔲𝔳𝔴𝔵𝔶𝔷𝔄𝔅ℭ𝔇𝔈𝔉𝔊ℌℑ𝔍𝔎𝔏𝔐𝔑𝔒𝔓𝔔ℜ𝔖𝔗𝔘𝔙𝔚𝔛𝔜ℨ"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def bold_gothic(text: str) -> str:
        src = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        dst = "𝖆𝖇𝖈𝖉𝖊𝖋𝖌𝖍𝖎𝖏𝖐𝖑𝖒𝖓𝖔𝖕𝖖𝖗𝖘𝖙𝖚𝖛𝖜𝖝𝖞𝖟𝕬𝕭𝕮𝕯𝕰𝕱𝕲𝕳𝕴𝕵𝕶𝕷𝕸𝕹𝕺𝕻𝕼𝕽𝕾𝕿𝖀𝖁𝖂𝖃𝖄𝖅"
        return Fonts._map(text, dict(zip(src, dst)))

    @staticmethod
    def cloud(text: str) -> str:
        return Fonts._map(text, {c: f"{c}͜͡" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def happy(text: str) -> str:
        pairs = {"a":"ă","b":"b̆","c":"c̆","d":"d̆","e":"ĕ","f":"f̆","g":"ğ","h":"h̆","i":"ĭ","j":"j̆","k":"k̆","l":"l̆","m":"m̆","n":"n̆","o":"ŏ","p":"p̆","q":"q̆","r":"r̆","s":"s̆","t":"t̆","u":"ŭ","v":"v̆","w":"w̆","x":"x̆","y":"y̆","z":"z̆"}
        m = {k: v + "̈" for k, v in pairs.items()}
        m.update({k.upper(): v.upper() + "̈" for k, v in pairs.items()})
        return Fonts._map(text, m)

    @staticmethod
    def sad(text: str) -> str:
        pairs = {"a":"ȃ","b":"b̑","c":"c̑","d":"d̑","e":"ȇ","f":"f̑","g":"g̑","h":"h̑","i":"ȋ","j":"j̑","k":"k̑","l":"l̑","m":"m̑","n":"n̑","o":"ȏ","p":"p̑","q":"q̑","r":"ȓ","s":"s̑","t":"t̑","u":"ȗ","v":"v̑","w":"w̑","x":"x̑","y":"y̑","z":"z̑"}
        m = {k: v + "̈" for k, v in pairs.items()}
        m.update({k.upper(): v.upper() + "̈" for k, v in pairs.items()})
        return Fonts._map(text, m)

    @staticmethod
    def special(text: str) -> str:
        reg = "🇦🇧🇨🇩🇪🇫🇬🇭🇮🇯🇰🇱🇲🇳🇴🇵🇶🇷🇸🇹🇺🇻🇼🇽🇾🇿"
        m = {c: reg[i] + " " for i, c in enumerate("abcdefghijklmnopqrstuvwxyz")}
        m.update({k.upper(): v for k, v in m.items()})
        return Fonts._map(text, m)

    @staticmethod
    def square(text: str) -> str:
        dst = "🄰🄱🄲🄳🄴🄵🄶🄷🄸🄹🄺🄻🄼🄽🄾🄿🅀🅁🅂🅃🅄🅅🅆🅇🅈🅉"
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def dark_square(text: str) -> str:
        dst = ["🅰︎","🅱︎","🅲︎","🅳︎","🅴︎","🅵︎","🅶︎","🅷︎","🅸︎","🅹︎","🅺︎","🅻︎","🅼︎","🅽︎","🅾︎","🅿︎","🆀︎","🆁︎","🆂︎","🆃︎","🆄︎","🆅︎","🆆︎","🆇︎","🆈︎","🆉︎"]
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def andalucia(text: str) -> str:
        dst = ["ꪖ","᥇","ᥴ","ᦔ","ꫀ","ᠻ","ᧁ","ꫝ","𝓲","𝓳","𝘬","ꪶ","ꪑ","ꪀ","ꪮ","ρ","𝘲","𝘳","𝘴","𝓽","ꪊ","ꪜ","᭙","᥊","ꪗ","ɀ"]
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def manga(text: str) -> str:
        dst = "卂乃匚ᗪ乇千ᘜ卄|ﾌҜㄥ爪几ㄖ卩Ҩ尺丂ㄒㄩᐯ山乂ㄚ乙"
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def stinky(text: str) -> str:
        return Fonts._map(text, {c: f"{c}̾" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def bubbles(text: str) -> str:
        return Fonts._map(text, {c: f"{c}̥ͦ" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def underline(text: str) -> str:
        return Fonts._map(text, {c: f"{c}͟" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def ladybug(text: str) -> str:
        dst = "ꍏꌃꏳꀷꏂꎇꁅꀍꀤ꒻ꀘ꒒ꎭꈤꂦᖘꆰꋪꌚ꓄ꀎ꒦ꅐꉧꌩꁴ"
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def rays(text: str) -> str:
        return Fonts._map(text, {c: f"{c}҉" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def birds(text: str) -> str:
        return Fonts._map(text, {c: f"{c}҈" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def slash(text: str) -> str:
        return Fonts._map(text, {c: f"{c}̸" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def stop(text: str) -> str:
        return Fonts._map(text, {c: f"{c}⃠" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def skyline(text: str) -> str:
        return Fonts._map(text, {c: f"{c}̺͆" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def arrows(text: str) -> str:
        return Fonts._map(text, {c: f"{c}͎" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def rvnes(text: str) -> str:
        dst = "ልጌርዕቿቻኗዘጎጋጕረጠክዐየዒዪነፕሁሀሠሸሃጊ"
        m = dict(zip("abcdefghijklmnopqrstuvwxyz", dst))
        m.update(dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", dst)))
        return Fonts._map(text, m)

    @staticmethod
    def strike(text: str) -> str:
        return Fonts._map(text, {c: f"{c}̶" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})

    @staticmethod
    def frozen(text: str) -> str:
        return Fonts._map(text, {c: f"{c}༙" for c in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"})


STYLES = {
    "typewriter": Fonts.typewriter,
    "outline": Fonts.outline,
    "serif": Fonts.serief,
    "bold_cool": Fonts.bold_cool,
    "cool": Fonts.cool,
    "small_cap": Fonts.smallcap,
    "script": Fonts.script,
    "script_bolt": Fonts.bold_script,
    "tiny": Fonts.tiny,
    "comic": Fonts.comic,
    "sans": Fonts.san,
    "slant_sans": Fonts.slant_san,
    "slant": Fonts.slant,
    "sim": Fonts.sim,
    "circles": Fonts.circles,
    "circle_dark": Fonts.dark_circle,
    "gothic": Fonts.gothic,
    "gothic_bolt": Fonts.bold_gothic,
    "cloud": Fonts.cloud,
    "happy": Fonts.happy,
    "sad": Fonts.sad,
    "special": Fonts.special,
    "squares": Fonts.square,
    "squares_bold": Fonts.dark_square,
    "andalucia": Fonts.andalucia,
    "manga": Fonts.manga,
    "stinky": Fonts.stinky,
    "bubbles": Fonts.bubbles,
    "underline": Fonts.underline,
    "ladybug": Fonts.ladybug,
    "rays": Fonts.rays,
    "birds": Fonts.birds,
    "slash": Fonts.slash,
    "stop": Fonts.stop,
    "skyline": Fonts.skyline,
    "arrows": Fonts.arrows,
    "qvnes": Fonts.rvnes,
    "strike": Fonts.strike,
    "frozen": Fonts.frozen,
}


def _page1_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [B("𝚃𝚢𝚙𝚎𝚠𝚛𝚒𝚝𝚎𝚛", "style+typewriter", style="primary", fancy=False), B("𝕆𝕦𝕥𝕝𝕚𝕟𝕖", "style+outline", style="primary", fancy=False), B("𝐒𝐞𝐫𝐢𝐟", "style+serif", style="primary", fancy=False)],
        [B("𝑺𝒆𝒓𝒊𝒇", "style+bold_cool", style="primary", fancy=False), B("𝑆𝑒𝑟𝑖𝑓", "style+cool", style="primary", fancy=False), B("Sᴍᴀʟʟ Cᴀᴘs", "style+small_cap", style="primary", fancy=False)],
        [B("𝓈𝒸𝓇𝒾𝓅𝓉", "style+script", style="primary", fancy=False), B("𝓼𝓬𝓻𝓲𝓹𝓽", "style+script_bolt", style="primary", fancy=False), B("ᵗⁱⁿʸ", "style+tiny", style="primary", fancy=False)],
        [B("ᑕOᗰIᑕ", "style+comic", style="primary", fancy=False), B("𝗦𝗮𝗻𝘀", "style+sans", style="primary", fancy=False), B("𝙎𝙖𝙣𝙨", "style+slant_sans", style="primary", fancy=False)],
        [B("𝘚𝘢𝘯𝘴", "style+slant", style="primary", fancy=False), B("𝖲𝖺𝗇𝗌", "style+sim", style="primary", fancy=False), B("Ⓒ︎Ⓘ︎Ⓡ︎Ⓒ︎Ⓛ︎Ⓔ︎Ⓢ︎", "style+circles", style="primary", fancy=False)],
        [B("🅒︎🅘︎🅡︎🅒︎🅛︎🅔︎🅢︎", "style+circle_dark", style="primary", fancy=False), B("𝔊𝔬𝔱𝔥𝔦𝔠", "style+gothic", style="primary", fancy=False), B("𝕲𝖔𝖙𝖍𝖎𝖈", "style+gothic_bolt", style="primary", fancy=False)],
        [B("C͜͡l͜͡o͜͡u͜͡d͜͡s͜͡", "style+cloud", style="primary", fancy=False), B("H̆̈ă̈p̆̈p̆̈y̆̈", "style+happy", style="primary", fancy=False), B("S̑̈ȃ̈d̑̈", "style+sad", style="primary", fancy=False)],
        [B("Next ➻", "nxt", style="success", icon=config.NAV_NEXT_EMOJI_ID), B("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)],
    ])


def _page2_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [B("🇸 🇵 🇪 🇨 🇮 🇦 🇱", "style+special", style="primary", fancy=False), B("🅂🅀🅄🄰🅁🄴🅂", "style+squares", style="primary", fancy=False), B("🆂︎🆀︎🆄︎🅰︎🆁︎🅴︎🆂︎", "style+squares_bold", style="primary", fancy=False)],
        [B("ꪖꪀᦔꪖꪶꪊᥴ𝓲ꪖ", "style+andalucia", style="primary", fancy=False), B("爪卂几ᘜ卂", "style+manga", style="primary", fancy=False), B("S̾t̾i̾n̾k̾y̾", "style+stinky", style="primary", fancy=False)],
        [B("B̥ͦu̥ͦb̥ͦb̥ͦl̥ͦe̥ͦs̥ͦ", "style+bubbles", style="primary", fancy=False), B("U͟n͟d͟e͟r͟l͟i͟n͟e͟", "style+underline", style="primary", fancy=False), B("꒒ꍏꀷꌩꌃꀎꁅ", "style+ladybug", style="primary", fancy=False)],
        [B("R҉a҉y҉s҉", "style+rays", style="primary", fancy=False), B("B҈i҈r҈d҈s҈", "style+birds", style="primary", fancy=False), B("S̸l̸a̸s̸h̸", "style+slash", style="primary", fancy=False)],
        [B("s⃠t⃠o⃠p⃠", "style+stop", style="primary", fancy=False), B("S̺͆k̺͆y̺͆l̺͆i̺͆n̺͆e̺͆", "style+skyline", style="primary", fancy=False), B("A͎r͎r͎o͎w͎s͎", "style+arrows", style="primary", fancy=False)],
        [B("ዪሀክቿነ", "style+qvnes", style="primary", fancy=False), B("S̶t̶r̶i̶k̶e̶", "style+strike", style="primary", fancy=False), B("F༙r༙o༙z༙e༙n༙", "style+frozen", style="primary", fancy=False)],
        [B("Back", "nxt+0", style="success", icon=config.NAV_BACK_EMOJI_ID), B("Close", "ui:close", style="danger", icon=config.NAV_CLOSE_EMOJI_ID)],
    ])


async def font_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    if ctx.args:
        source_text = " ".join(ctx.args)
    elif msg.reply_to_message and (msg.reply_to_message.text or msg.reply_to_message.caption):
        source_text = msg.reply_to_message.text or msg.reply_to_message.caption
    else:
        await say(ctx, chat.id, T("<blockquote>Usage: <code>/font Your Text Here</code> (or reply to a message).</blockquote>"), reply_to=msg.message_id)
        return

    sent = await say(ctx, chat.id, f"<blockquote>{esc(source_text)}</blockquote>", reply_to=msg.message_id, reply_markup=_page1_kb())
    _SOURCE_TEXT_CACHE.set((sent.chat_id, sent.message_id), source_text)


async def style_direct_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    if not ctx.args or len(ctx.args) < 2:
        names = ", ".join(f"<code>{k}</code>" for k in list(STYLES.keys())[:12])
        await say(ctx, chat.id, T(f"<blockquote>Usage: <code>/style &lt;name&gt; &lt;text&gt;</code>\nExamples: {names}...</blockquote>"), reply_to=msg.message_id)
        return
    key = ctx.args[0].lower()
    fn = STYLES.get(key)
    if not fn:
        await say(ctx, chat.id, T(f"<blockquote>Unknown style <code>{esc(key)}</code>. Use <code>/font &lt;text&gt;</code> to browse all 39 styles.</blockquote>"), reply_to=msg.message_id)
        return
    styled = fn(" ".join(ctx.args[1:]))
    await say(ctx, chat.id, f"<blockquote>{esc(styled)}</blockquote>", reply_to=msg.message_id)


async def font_nav_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy:
        return
    await qy.answer()
    kb = _page2_kb() if qy.data == "nxt" else _page1_kb()
    try:
        await qy.edit_message_reply_markup(reply_markup=kb)
    except Exception:
        pass


async def font_style_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    qy = update.callback_query
    if not qy or not qy.data:
        return
    _, style_key = qy.data.split("+", 1)
    fn = STYLES.get(style_key)
    if not fn:
        await qy.answer("Unknown style.", show_alert=True)
        return

    key = (qy.message.chat_id, qy.message.message_id)
    source_text = _SOURCE_TEXT_CACHE.get(key)
    if source_text is None:
        reply = qy.message.reply_to_message
        if reply and (reply.text or reply.caption):
            raw = reply.text or reply.caption
            parts = raw.split(None, 1)
            source_text = parts[1] if len(parts) > 1 else raw
        else:
            await qy.answer("Original text expired. Resend /font.", show_alert=True)
            return

    new_text = fn(source_text)
    await qy.answer()
    try:
        await qy.edit_message_text(f"<blockquote>{esc(new_text)}</blockquote>", parse_mode="HTML", reply_markup=qy.message.reply_markup)
    except Exception:
        pass


def register(app):
    dual_command(app, ["font", "fonts"], font_cmd, group_only=False)
    dual_command(app, "style", style_direct_cmd, group_only=False)
    app.add_handler(CallbackQueryHandler(font_nav_cb, pattern=r"^nxt"))
    app.add_handler(CallbackQueryHandler(font_style_cb, pattern=r"^style\+"))
