"""Optional public mention entry. No provider or AI activation at startup."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

import aiohttp
import discord
from discord.ext import commands

import config
from features.ai_pilot import NOTICE

NONE = discord.AllowedMentions.none()
UNAVAILABLE = "暫時無法處理，請重新提問。"
TTL = timedelta(seconds=90)


@dataclass(frozen=True)
class Source:
    guild: int
    channel: int
    author: int
    message: int


@dataclass(frozen=True)
class Quote:
    game: str
    available: int
    cycle: int
    trial: bool = False


class Questions(Protocol):
    """Implementation must re-read the source, route and both parties' eligibility.

    No history or private chat context. Deduplicate by source across restarts,
    atomically reserve the quoted Terra point before use, keep unknown charges
    held, and publish at most one safe, mention-free reply to the same source.
    """
    def now(self): ...
    async def offer(self, source: Source) -> bool: ...
    async def quote(self, source: Source) -> Quote | None: ...
    async def confirm(self, source: Source, quote: Quote) -> bool: ...


def question(message, bot_user):
    if (not bot_user or not message.guild or message.guild.id != config.GUILD_ID
            or message.author.bot or message.webhook_id is not None
            or not isinstance(message.channel, discord.TextChannel)
            or message.channel.guild.id != message.guild.id
            or message.type is not discord.MessageType.default or message.reference is not None
            or message.edited_at is not None or message.attachments or message.stickers
            or message.mention_everyone or message.role_mentions
            or [m.id for m in message.mentions] != [bot_user.id]):
        return None
    content = message.content.strip()
    for tag in (f"<@{bot_user.id}>", f"<@!{bot_user.id}>"):
        if content.startswith(tag):
            prompt = content[len(tag):].strip()
            if (not prompt or prompt.startswith(("/", "!", "`")) or "@" in prompt
                    or "<#" in prompt or len(prompt.encode()) > 512):
                return None
            return prompt
    return None


class PublicQuestions(commands.Cog):
    def __init__(self, bot, service: Questions | None = None):
        self.bot = bot
        self.service = service

    def cog_unload(self):
        if isinstance(self.service, TrialQuestions):
            self.service.pilot.enabled = False
        self.service = None

    @commands.Cog.listener()
    async def on_message(self, message):
        service = self.service
        if service is None:
            return
        prompt = question(message, self.bot.user)
        if not prompt or self.bot.get_command(prompt.split()[0]):
            return
        source = Source(message.guild.id, message.channel.id, message.author.id, message.id)
        expiry = message.created_at + TTL
        if not message.created_at <= service.now() < expiry:
            return
        try:
            offered = await service.offer(source)
        except Exception:
            return
        if offered is not True or self.service is not service or service.now() >= expiry:
            return
        try:
            await message.reply("答案會在本頻道公開，只有提問者可以確認。確認前不扣點。",
                                view=Ask(self, source, expiry), silent=True,
                                mention_author=False, allowed_mentions=NONE)
        except (discord.HTTPException, aiohttp.ClientError, OSError):
            # Delivery may be uncertain. Never retry or redirect to another channel.
            return


class Ask(discord.ui.View):
    def __init__(self, cog, source, expiry):
        super().__init__(timeout=90)
        self.cog, self.source, self.expiry = cog, source, expiry
        self.service = cog.service
        self.used = False

    def valid(self, i):
        return (not self.used and not self.is_finished()
                and self.cog.service is self.service and self.service.now() < self.expiry
                and i.client is self.cog.bot and i.guild_id == self.source.guild
                and i.channel_id == self.source.channel and i.user.id == self.source.author
                and not i.user.bot)

    @discord.ui.button(label="私人預覽")
    async def preview(self, i, button):
        if not self.valid(i):
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        await i.response.defer(ephemeral=True, thinking=True)
        if not self.valid(i):
            return await i.edit_original_response(content=UNAVAILABLE, allowed_mentions=NONE)
        try:
            quote = await self.service.quote(self.source)
        except Exception:
            quote = None
        if not self.valid(i) or not isinstance(quote, Quote) or type(quote.available) is not int:
            return await i.edit_original_response(content=UNAVAILABLE, allowed_mentions=NONE)
        if quote.available < 1:
            return await i.edit_original_response(content="AI 點不足，未扣點。", allowed_mentions=NONE)
        text = ("只會把今次公開問題交給 AI，答案會在原頻道公開。Terra 預留 1 點，"
                f"現有 {quote.available} 點，確認後餘 {quote.available - 1} 點。")
        if quote.trial:
            text = "免費試用，不扣點。答案會在原頻道公開。"
        text += "\n" + NOTICE
        await i.edit_original_response(content=text, view=Approval(self, quote), allowed_mentions=NONE)


class Approval(discord.ui.View):
    def __init__(self, entry, quote):
        super().__init__(timeout=90)
        self.entry, self.quote = entry, quote

    async def decide(self, i, yes):
        if (self.is_finished() or not self.entry.valid(i)
                or not i.message or i.message.flags.ephemeral is not True):
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        self.entry.used = True
        self.entry.stop()
        self.stop()
        if not yes:
            return await i.response.edit_message(content="已取消，未扣點。", view=None, allowed_mentions=NONE)
        await i.response.defer(ephemeral=True, thinking=True)
        text = "結果待確認，請先查錢包，勿重複提交。"
        if self.quote.trial:
            text = "暫時未能確認結果，請勿重複提交。"
        if self.entry.cog.service is self.entry.service and self.entry.service.now() < self.entry.expiry:
            try:
                result = await self.entry.service.confirm(self.entry.source, self.quote)
                if result is True:
                    text = "已在原頻道回答。"
                elif result is False:
                    text = "問題、權限或額度有變，未新增扣點。"
            except Exception:
                pass
        else:
            text = UNAVAILABLE
        await i.edit_original_response(content=text, allowed_mentions=NONE)

    @discord.ui.button(label="確認公開回答", style=discord.ButtonStyle.primary)
    async def accept(self, i, button):
        await self.decide(i, True)

    @discord.ui.button(label="取消")
    async def cancel(self, i, button):
        await self.decide(i, False)


async def setup(bot):
    await bot.add_cog(PublicQuestions(bot))


def render_answer(text):
    if not text:
        return None
    rendered = "AI · " + discord.utils.escape_markdown(text)
    return rendered if len(rendered.encode("utf-16-le")) <= 4000 else None


class TrialQuestions:
    """Injected only. resolve returns an authorised, still-readable original or None."""
    def __init__(self, bot, pilot, resolve):
        self.bot, self.pilot, self.resolve = bot, pilot, resolve
        self.now = pilot.clock

    async def current(self, source):
        if self.pilot.enabled is not True or not self.pilot.grant_active():
            return None
        m = await self.resolve(source)
        if (not m or not question(m, self.bot.user)
                or Source(m.guild.id, m.channel.id, m.author.id, m.id) != source
                or not m.created_at <= self.now() < m.created_at + TTL):
            return None
        return m

    async def offer(self, source):
        if not await self.current(source):
            return False
        return await self.pilot.offer(source.message)

    async def quote(self, source):
        if await self.current(source) and self.pilot.accepting():
            return Quote("", 1, source.message, trial=True)

    async def confirm(self, source, quote):
        original = await self.current(source)
        if not original or quote != Quote("", 1, source.message, trial=True):
            return False
        prompt = question(original, self.bot.user)

        async def permitted():
            m = await self.current(source)
            return bool(m and question(m, self.bot.user) == prompt)

        text = await self.pilot.ask(source.message, prompt, consent=True, permitted=permitted)
        rendered = render_answer(text)
        if rendered is None:
            return None
        await original.channel.send(rendered, silent=True,
                             mention_author=False, allowed_mentions=NONE, suppress_embeds=True,
                             reference=original.to_reference(fail_if_not_exists=True))
        return True


class PrivateQuestion(discord.ui.Modal, title="私人提問"):
    """Provide a private draft to its author. The modal never starts a model call."""
    def __init__(self, pilot, owner, channel, access):
        super().__init__(timeout=90)
        self.pilot, self.owner, self.channel, self.access = pilot, owner, channel, access
        self.expiry = pilot.clock() + TTL
        self.prompt = discord.ui.TextInput(label="只交出今次問題，不包含對話紀錄", max_length=120)
        self.add_item(self.prompt)

    def owns(self, i):
        return (i.guild_id == config.GUILD_ID and i.channel_id == self.channel
                and i.user.id == self.owner and not i.user.bot)

    async def valid(self, i):
        if (not self.owns(i) or self.pilot.enabled is not True
                or self.pilot.clock() >= self.expiry or not self.pilot.grant_active()):
            return False
        return ((await self.access(i)) is True and self.pilot.enabled is True
                and self.pilot.clock() < self.expiry and self.pilot.grant_active())

    async def on_submit(self, i):
        frozen = self.prompt.value
        if (self.is_finished() or not await self.valid(i) or self.is_finished()
                or not self.pilot.accepting()):
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        self.stop()
        await i.response.send_message("免費試用，答案只供本人查看。"+NOTICE,
                                      ephemeral=True, view=PrivateConsent(self, i.id, frozen), allowed_mentions=NONE)


class PrivateConsent(discord.ui.View):
    def __init__(self, form, request, frozen):
        super().__init__(timeout=90)
        self.form, self.request, self.frozen = form, request, frozen

    async def decide(self, i, yes):
        if (not i.message or i.message.flags.ephemeral is not True
                or not self.form.owns(i) or self.is_finished()):
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        if not yes:
            # Withdraw before any await, even when fresh access is no longer available.
            self.stop()
            return await i.response.edit_message(content="已取消。", view=None, allowed_mentions=NONE)
        if not await self.form.valid(i) or self.is_finished():
            return await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)
        self.stop()
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            text = await self.form.pilot.ask(self.request, self.frozen,
                                             consent=True, permitted=lambda: self.form.valid(i))
        except Exception:
            text = None
        result = render_answer(text) or UNAVAILABLE
        await i.edit_original_response(content=result, allowed_mentions=NONE)

    @discord.ui.button(label="確認私人提問", style=discord.ButtonStyle.primary)
    async def accept(self, i, button):
        await self.decide(i, True)

    @discord.ui.button(label="取消")
    async def cancel(self, i, button):
        await self.decide(i, False)
