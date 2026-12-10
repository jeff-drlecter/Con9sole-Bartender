"""Conservative new-message LFG prompts; no AI, history scan or auto-signup."""
import asyncio
import logging
import re
import time
from dataclasses import dataclass
from types import SimpleNamespace

import discord
import config
from core.channel_names import is_squad_chat_name
from core.ui import SafeView
from features.plan_browse_ui import can_pick, clipped, words
from features.plan_services import AccessError, fresh_source, query
from features.squad_plans import confirmed, tonight_end

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()


# Whole utterances, not keyword matches. Unknown/long/quoted sentences stay silent.
@dataclass(frozen=True)
class Request:
    kind: str
    missing: int | None = None


TIME = r'(?:今晚|而家|現在)'
PUNCTUATION = r'[?？!！。]*'
RULES = (
    ('join', re.compile(TIME + r'(?:(?:仲)?有[冇無]位|還有位嗎|有位嗎)' + PUNCTUATION)),
    ('join', re.compile(r'(?:' + TIME + r')?(?:我想加入|想加入一局|我想跟局)' + PUNCTUATION)),
    ('ask', re.compile(TIME + r'(?:有[冇無]|有[冇無]人(?:踢|玩|打機|組隊|一齊玩|一齊踢)|'
                      r'有人(?:玩|組隊|一起玩)嗎|有人嗎)' + PUNCTUATION)),
    ('recruit', re.compile(r'(?:' + TIME + r')?(?:欠|缺|尚欠|差)([1-9][0-9]?)(?:人|個)' + PUNCTUATION)),
)


def intent(content):
    if not isinstance(content, str) or len(content) > 60:
        return None
    text = re.sub(r'[ \t\u3000]', '', content.strip())
    for kind, pattern in RULES:
        match = pattern.fullmatch(text)
        if match:
            missing = int(match[1]) if kind == 'recruit' else None
            if missing is not None:
                from features.squad_plans import counts
                counts(1, missing)  # Same input constraints as the existing form.
            return Request(kind, missing)
    return None


def configured_game(cog, channel):
    """Only the existing explicitly configured game destination, never name alone."""
    from cogs.squad_plans import game_hint
    if (not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID
            or channel.category_id == config.TEMPLATE_CATEGORY_ID
            or not is_squad_chat_name(channel.name)):
        return ''
    cards = cog.bot.get_cog('SquadCards')
    settings = cards.state.get('settings', {}) if cards else {}
    routes = dict(settings.get('routes', {}))
    if 'category' in settings:
        routes.setdefault(str(settings['category']), settings.get('destination'))
    if routes.get(str(channel.category_id)) != channel.id:
        return ''
    return game_hint(channel)


class Prompts:
    CHANNEL_SECONDS = 600
    USER_SECONDS = 1800

    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.started = clock()
        self.channels, self.users = {}, {}

    async def receive(self, cog, message):
        from cogs.squad_plans import allowed, can_read
        now = self.clock()
        request = intent(message.content)
        if (not message.guild or message.guild.id != config.GUILD_ID or message.author.bot
                or getattr(message, 'webhook_id', None) or getattr(message, 'reference', None)
                or getattr(message, 'edited_at', None) or getattr(message, 'message_snapshots', ())
                or message.type != discord.MessageType.default
                or getattr(message, 'mentions', ()) or getattr(message, 'role_mentions', ())
                or getattr(message, 'mention_everyone', False) or request is None
                or not self.started <= message.created_at.timestamp() <= now + 5
                or now - message.created_at.timestamp() > 120):
            return
        channel, author = message.channel, message.author
        if not configured_game(cog, channel):
            return
        i = SimpleNamespace(guild_id=message.guild.id, user=author, channel=channel)
        if not can_read(i) or not allowed(i):
            return
        permissions = channel.permissions_for(message.guild.me)
        if not all(getattr(permissions, name) for name in ('view_channel', 'send_messages', 'read_message_history')):
            return
        # Reserve before awaiting; retain on uncertain failure and never retry.
        self.channels = {k: until for k, until in self.channels.items() if until > now}
        self.users = {k: until for k, until in self.users.items() if until > now}
        if channel.id in self.channels or author.id in self.users:
            return
        self.channels[channel.id] = now + self.CHANNEL_SECONDS
        self.users[author.id] = now + self.USER_SECONDS
        prompt = ('想找可以加入的約局嗎？' if request.kind == 'join' else
                  f'想把尚欠 {request.missing} 人整理成約局草稿嗎？' if request.kind == 'recruit' else
                  '想約一局找隊友嗎？')
        try:
            await message.reply(prompt + '\n只有原發問人可開啟自己的私人表單或查看今晚約局；確認前不會發起約局。10 分鐘後到期，不會再提醒。',
                view=PromptView(cog, author.id, message.guild.id, channel.id, request=request, clock=self.clock),
                mention_author=False, allowed_mentions=NONE, silent=True)
        except (discord.HTTPException, OSError):
            log.warning('Squad chat prompt delivery unconfirmed; cooldown retained')


class PromptView(SafeView):
    def __init__(self, cog, owner, guild, channel, *, request=Request('ask'), clock=time.time, expires=None):
        super().__init__(timeout=600)
        self.cog, self.owner, self.guild, self.channel = cog, owner, guild, channel
        self.request = request
        if request.kind == 'join':
            self.remove_item(self.draft)
            self.add_item(self.draft)
            self.browse.style = discord.ButtonStyle.primary
            self.draft.style = discord.ButtonStyle.secondary
        self.clock = clock
        self.expires = clock() + 600 if expires is None else expires

    async def authorize(self, i):
        from cogs.squad_plans import allowed
        if (i.user.id != self.owner or i.guild_id != self.guild or i.channel_id != self.channel
                or self.is_finished() or self.clock() >= self.expires):
            raise AccessError('denied')
        member, channel = await fresh_source(i.guild, self.owner, self.channel)
        if (self.clock() >= self.expires or not configured_game(self.cog, channel)
                or not allowed(SimpleNamespace(guild_id=i.guild_id, user=member, channel=channel))):
            raise AccessError('denied')
        return channel

    async def denied(self, i, *, deferred=False):
        content = words(i, '提示已到期，或目前無法核對你的頻道權限。請開啟自己的 /約局。',
                       '提示已到期，或者暫時核對唔到你嘅頻道權限。請開啟自己嘅 /約局。')
        if deferred:
            await i.edit_original_response(content=content, embed=None, view=None, allowed_mentions=NONE)
        else:
            await i.response.send_message(content, ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label='是，幫我約一局', style=discord.ButtonStyle.primary)
    async def draft(self, i, button):
        # Modal must be the initial response: leave time for a private failure reply.
        try:
            channel = await asyncio.wait_for(self.authorize(i), timeout=1.8)
        except (AccessError, discord.HTTPException, OSError, TimeoutError):
            await self.denied(i)
            return
        from cogs.squad_plans import PlanForm
        from features.wording import modal_copy
        seed = {'missing': self.request.missing} if self.request.missing is not None else None
        await i.response.send_modal(modal_copy(i.user, PlanForm(self.cog, channel, seed=seed)))

    @discord.ui.button(label='查看今晚約局')
    async def browse(self, i, button):
        await i.response.defer(ephemeral=True)
        try:
            await self.authorize(i)
            rows = await query(self.cog, i.guild, i.user.id, channel_id=self.channel)
            await self.authorize(i)
            # The fresh permission lookup can yield while another member joins.
            # Recompute vacancies without yielding, retaining only the checked card.
            current = []
            now = self.cog.book.clock()
            for row in rows:
                plan = self.cog.book.get(row['id'])
                if (not plan or i.user.id in plan['members'] or plan['channel'] != self.channel
                        or row['url'] != f"https://discord.com/channels/{self.guild}/{self.channel}/{plan['message']}"):
                    continue
                row = dict(row, remaining=None if plan['capacity'] is None else
                           max(0, plan['capacity'] - plan['party'] - len(confirmed(plan))))
                if can_pick(self.cog, row, i.user.id) and row['start'] < tonight_end(now):
                    current.append(row)
            rows = current
        except (AccessError, discord.HTTPException, OSError):
            await self.denied(i, deferred=True)
            return
        embed = discord.Embed(title=words(i, '本頻道今晚約局', '本頻道今晚有咩局'), colour=0x4087DE)
        for row in rows[:10]:
            places = '招募人數不限' if row['remaining'] is None else f"尚有 {row['remaining']} 個名額"
            embed.add_field(name=clipped(row['game'], 80), inline=False,
                value=f"<t:{int(row['start'])}:f> · {places}\n{clipped(row['mode'], 100)}\n[查看原卡及報名]({row['url']})")
        embed.description = (f'已核對 {len(rows)} 個可加入約局，顯示前 10 個。' if rows else
            words(i, '目前沒有核對到本頻道今晚可加入的約局。可按「是，幫我約一局」填寫私人草稿。',
                     '暫時未核對到本頻道今晚可加入嘅局。可按「是，幫我約一局」填私人草稿。'))
        embed.set_footer(text='截至下一個香港／台灣時間 04:00 · 名額以原卡為準 · 未代你報名')
        view = PromptView(self.cog, self.owner, self.guild, self.channel, request=self.request, clock=self.clock, expires=self.expires)
        view.browse.label = words(i, '重新查看今晚約局', '再睇今晚有咩局')
        await i.edit_original_response(embed=embed, view=view, allowed_mentions=NONE)
