"""Private, on-demand phrase conversion. Never send chat to a translation service."""
import asyncio
import hashlib
import re

import discord

from core.card_navigation import MainMenuButton, MainMenuView
from core.private_source import SourceUnavailable, fresh_access
from core.ui import SafeView
from features.language_preferences import language
from features.menu_actions import is_private_component
from features.message_apps import CardSource, NONE

# Hong Kong, Taiwan, neutral; variants follow the three preferred spellings.
_PHRASES = (
    ("差一個人", "缺一人", "還缺一位隊友", "差一隻腳", "仲差一個人", "還缺一人"),
    ("仲差兩個人", "還缺兩人", "還缺兩位隊友", "差兩個人", "缺兩人"),
    ("唔開咪都得", "不開麥也可以", "可以不開麥克風", "可以唔開咪", "可以不開麥"),
    ("要開咪", "要開麥", "需要開麥克風"),
    ("有冇人想組隊", "有人要揪團嗎", "有人想組隊嗎"),
    ("今晚幾點開波", "今晚幾點開打", "今晚幾點開始"),
    ("等齊人先開", "等人到齊再開", "等人到齊再開始"),
    ("打多一場先收", "再打一場就收", "再打一場就結束"),
    ("打完呢場我就走", "打完這場我就離開", "打完這場我就離開"),
    ("新手都可以入隊", "新手也能加入", "也歡迎新手加入"),
    ("我遲少少到", "我會晚一點到", "我會晚一點到"),
)
_INDEX = {word: row for row in _PHRASES for word in row}
_LOCAL_VARIANTS = {
    "hk": {"差一隻腳", "仲差一個人", "可以唔開咪"},
    "tw": {"還缺一人", "缺兩人", "可以不開麥"},
}
_LOCALES = {"hk": (0, "香港"), "tw": (1, "台灣"), "neutral": (2, "中性繁中")}
# Whole expressions only. Don't match substrings of names, negated expressions or IDs.
# A clock can immediately precede a phrase, e.g. 今晚 9 點差一隻腳.
_BOUNDARY = r"[\s，。！？、；,.!?;]"
_TERM = re.compile(
    r"(?:^|(?<=" + _BOUNDARY + r")|(?<=\d點)|(?<=\d 點))"
    + "(?:" + "|".join(map(re.escape, sorted(_INDEX, key=len, reverse=True))) + ")"
    + r"(?=$|" + _BOUNDARY + ")"
)
# Scan independently so a labelled ID can't consume the start of a fenced code block,
# or the first closing parenthesis of a Markdown link expose the rest of its URL.
_PROTECTED = (
    re.compile(r"(`{1,3})[\s\S]*?(?:\1|\Z)"),
    re.compile(r"(?m)^ *>[^\n]*|<[^>\n]*>"),
    re.compile(r"\|\|[\s\S]*?(?:\|\||\Z)"),
    re.compile(r"\[[^\]\n]*\]\([^\n]*?\)"),
    re.compile(r"\b(?:[a-z][a-z0-9+.-]{0,31}://|[a-z0-9.-]+\.[a-z]{2,}/)\S+", re.I | re.ASCII),
    re.compile(
        # Treat labelled fields conservatively. Match a compound label before
        # a bare platform so a value on the following line is also protected.
        r"(?<![a-z])(?:(?:(?:game|riot|steam|psn|ea|xbox|switch|epic|discord|ubisoft|battle(?:\.net)?)"
        r"[ \t]*)?(?:id|tag|username|nickname|gamertag)|[a-z0-9._-]{1,32}(?:id|tag)(?=[ \t]*[:：=])"
        r"|riot|steam|psn|ea|xbox|switch|名稱|暱稱|用戶名|遊戲名|角色名|玩家名|名字|帳號|代號)"
        r"(?:[ \t]*(?:[:：=]|係|是|為|叫|is\b)|\s)\s*[^\n]*", re.I),
)
UNAVAILABLE = "無法核對這則文字訊息或目前的讀取權限，請重新選擇。"


def convert(text, locale):
    column, _ = _LOCALES[locale]
    protected = bytearray(len(text))
    for pattern in _PROTECTED:
        for part in pattern.finditer(text):
            protected[part.start():part.end()] = b"\x01" * (part.end() - part.start())

    def replace(match):
        if any(protected[match.start():match.end()]):
            return match[0]
        row = _INDEX[match[0]]
        return match[0] if match[0] in _LOCAL_VARIANTS.get(locale, ()) else row[column]

    return _TERM.sub(replace, text)


def revision(message):
    if (message.type not in (discord.MessageType.default, discord.MessageType.reply)
            or message.flags.ephemeral or message.flags.forwarded or message.message_snapshots
            or (message.reference and message.reference.type == discord.MessageReferenceType.forward)
            or not message.content.strip()):
        raise SourceUnavailable()
    return message.type, message.edited_at, hashlib.sha256(message.content.encode()).digest()


async def offer(i, message):
    try:
        if (i.type != discord.InteractionType.application_command
                or str(i.data.get("target_id")) != str(message.id)):
            raise SourceUnavailable()
        source = CardSource.capture(i, message)
        view = Translation(i.user.id, source, revision(message))
    except (AttributeError, SourceUnavailable):
        return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
    reply = await i.response.send_message(
        "只按你的語境偏好轉換這則訊息的常用遊戲用語。只有你看得到，兩分鐘內有效。",
        view=view, ephemeral=True, allowed_mentions=NONE)
    view.receipt_id = reply.message_id or (await i.original_response()).id


class Translation(SafeView):
    def __init__(self, owner, source, version):
        super().__init__(timeout=120)
        self.owner = owner
        self.source = source
        self.version = version
        self.receipt_id = None
        self.expires = asyncio.get_running_loop().time() + 120
        self.add_item(MainMenuButton())

    async def result(self, i):
        s = self.source
        if s.target != self.owner:
            author = await i.guild.fetch_member(s.target)
            if author.bot or author.id != s.target or author.guild.id != s.guild:
                raise SourceUnavailable()
        reader, channel = await fresh_access(i.guild, self.owner, s.channel)
        if (reader.id != self.owner or reader.bot or reader.guild.id != s.guild
                or channel.guild.id != s.guild or channel.id != s.channel):
            raise SourceUnavailable()
        current = await channel.fetch_message(s.message)
        if (CardSource.capture(i, current) != s or revision(current) != self.version
                or asyncio.get_running_loop().time() >= self.expires):
            raise SourceUnavailable()
        locale = language(reader)
        text = convert(current.content, locale)
        title = "港台用語翻譯 · " + _LOCALES[locale][1]
        if text == current.content:
            text = {"hk": "冇適合轉換嘅常用語，原文保持不變。", "tw": "沒有需要轉換的常用語，保留原文。",
                    "neutral": "沒有適合轉換的常用語，保留原文。"}[locale]
        elif len(text.encode("utf-16-le")) > 8192:
            text = "轉換後文字太長，請選擇較短的訊息。"
        return discord.Embed(title=title, description=text).set_footer(text="本機用語轉換 · 未識別的內容保留原文")

    @discord.ui.button(label="港台用語翻譯", style=discord.ButtonStyle.primary)
    async def translate(self, i, button):
        if (self.is_finished() or asyncio.get_running_loop().time() >= self.expires
                or not is_private_component(i) or i.user.id != self.owner
                or not self.source.matches(i) or self.receipt_id is None or i.message.id != self.receipt_id):
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        self.stop()
        # A deferred component update can only replace the bound, already private prompt.
        await i.response.defer(ephemeral=True)
        try:
            async with asyncio.timeout(10):
                embed = await self.result(i)
        except Exception:
            # Never pass a source payload or a transport exception to the error logger.
            return await i.edit_original_response(content=UNAVAILABLE, view=None, allowed_mentions=NONE)
        await i.edit_original_response(content=None, embed=embed, view=MainMenuView.receipt(), allowed_mentions=NONE)

    async def on_error(self, interaction, error, item):
        # A failed delivery may include message text. Never log or resend it.
        self.stop()
        if not interaction.response.is_done():
            try:
                await interaction.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
            except (discord.HTTPException, OSError):
                pass
