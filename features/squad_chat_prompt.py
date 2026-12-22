"""Conservative new-message LFG prompts; no AI, history scan or auto-signup."""
import asyncio
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from types import SimpleNamespace

import discord
import config
from core.channel_names import plain_channel_name, squad_chat_label
from core.ui import SafeView
from core.squad_modes import DOUBLE_UP, GAME_LABELS
from features.squad_game_chat import GATHER_ROUTES, SPORTS, approved_chat, excluded_chat_category, mode_intent, routed_chat_label
from features.squad_natural import natural_intent
from features.plan_browse_ui import can_pick, clipped, words
from features.plan_services import AccessError, fresh_source, query
from features.squad_plans import confirmed, tonight_end
from features.squad_phrase_rules import get_rules

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()


# Whole utterances, not keyword matches. Unknown/long/quoted sentences stay silent.
@dataclass(frozen=True)
class Request:
    kind: str
    missing: int | None = None
    mode: str | None = None
    beginner: bool = False
    detail: str | None = None
    no_mic: bool = False

    @property
    def focus(self):
        return ' · '.join(filter(None, (self.detail, '希望有人帶領' if self.beginner else None,
                                        '不開麥' if self.no_mic else None)))

    @property
    def label(self):
        return ' · '.join(filter(None, (self.mode, self.focus)))


TIME = r'(?:今晚|而家|現在)'
PUNCTUATION = r'[?？!！。]*'
RULES = (
    ('interest', re.compile(r'今晚[?？]+')),
    ('join', re.compile(TIME + r'(?:(?:仲)?有[冇無]位|還有位嗎|有位嗎)' + PUNCTUATION)),
    ('join', re.compile(r'(?:' + TIME + r')?(?:我想加入|想加入一局|我想跟局)' + PUNCTUATION)),
    ('ask', re.compile(TIME + r'(?:有[冇無]|有[冇無]人(?:踢|玩|打機|組隊|一齊玩|一齊踢)|'
                      r'有人(?:玩|組隊|一起玩)嗎|有人嗎)' + PUNCTUATION)),
    ('recruit', re.compile(r'(?:' + TIME + r')?(?:欠|缺|尚欠|差)([1-9][0-9]?)(?:人|個)' + PUNCTUATION)),
)


def intent(content, game=None):
    if not isinstance(content, str) or len(content) > 60:
        return None
    text = re.sub(r'[ \t\u3000]', '', content.strip())
    if game and game not in ('EA SPORTS FC', '測試遊戲') and '踢' in text:
        return None
    if game == 'EA SPORTS FC' and re.fullmatch(r'今晚有[冇無]波[?？!！。]*', text):
        return Request('interest')
    if match := natural_intent(text, game):
        return Request('recruit' if match.missing else 'interest', match.missing,
                       match.mode, match.beginner, match.detail, match.no_mic)
    if match := mode_intent(text, game):
        mode, missing = match
        return Request('recruit' if missing else 'interest', missing, mode)
    for kind, pattern in RULES:
        match = pattern.fullmatch(text)
        if match:
            missing = int(match[1]) if kind == 'recruit' else None
            if missing is not None:
                from features.squad_plans import counts
                counts(1, missing)  # Same input constraints as the existing form.
            return Request(kind, missing)
    return None


GAME_CHATS = {**GATHER_ROUTES, **SPORTS}
_GAME_PREFIXES = {game: slug for slug, game in GAME_LABELS.items()}
_GAME_PREFIXES.update({game: slug for _, slug, game in GAME_CHATS.values()})


def channel_intent(text, channel_id, game):
    route = GAME_CHATS.get(channel_id)
    return intent(text, game if route and route[2] == game else None)


def configured_game(cog, channel):
    """Only the existing explicitly configured game destination, never name alone."""
    from cogs.squad_plans import game_hint
    if (not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID
            or channel.category_id == config.TEMPLATE_CATEGORY_ID):
        return ''
    cards = cog.bot.get_cog('SquadCards')
    settings = cards.state.get('settings') if cards else None
    if not isinstance(settings, dict) or not isinstance(settings.get('routes', {}), dict):
        return ''
    routes = dict(settings.get('routes', {}))
    if 'category' in settings:
        routes.setdefault(str(settings['category']), settings.get('destination'))
    if not approved_chat(channel, routes, game_hint(channel)):
        return ''
    if channel.id in SPORTS:
        parent, _, game = SPORTS[channel.id]
        if (game_hint(channel) != game or not routed_chat_label(channel)
                or any(k != str(parent) and v == channel.id for k, v in routes.items())):
            return ''
    if channel.id == config.SQUAD_TEST_CHANNEL_ID:
        if (plain_channel_name(channel.name) == '體驗交流'
                and plain_channel_name(getattr(channel.category, 'name', '')) == '功能測試區'
                and not channel.permissions_for(channel.guild.default_role).view_channel):
            return '測試遊戲'
        return ''
    label = squad_chat_label(channel.name)
    game = game_hint(channel)
    if label == '聊天組隊' and channel.id not in GAME_CHATS:
        # A legacy admin route may not borrow another game's prefix or pinned parent.
        slug = _GAME_PREFIXES.get(game)
        if (not slug or not squad_chat_label(channel.name, slug) or excluded_chat_category(channel)
                or any(parent == channel.category_id for parent, _, _ in SPORTS.values())
                or any(k != str(channel.category_id) and v == channel.id for k, v in routes.items())):
            return ''
    return game if label else ''


def eligible(cog, guild, channel, member):
    from cogs.squad_plans import allowed, can_read
    if (member is None or channel is None or guild.me is None or not configured_game(cog, channel)
            or getattr(member, 'pending', False) or getattr(member, 'bot', False)):
        return False
    interaction = SimpleNamespace(guild_id=guild.id, user=member, channel=channel)
    bot_permissions = channel.permissions_for(guild.me)
    return (can_read(interaction) and allowed(interaction)
            and all(getattr(bot_permissions, field, False)
                    for field in ('view_channel', 'send_messages', 'read_message_history')))


class Prompts:
    CHANNEL_SECONDS = 600
    USER_SECONDS = 1800

    def __init__(self, *, clock=time.time):
        self.clock = clock
        self.started = clock()
        self.channels, self.users = {}, {}

    async def receive(self, cog, message):
        now = self.clock()
        if (not message.guild or message.guild.id != config.GUILD_ID or message.author.bot
                or getattr(message, 'webhook_id', None) or getattr(message, 'reference', None)
                or getattr(message, 'edited_at', None) or getattr(message, 'message_snapshots', ())
                or message.type != discord.MessageType.default
                or getattr(message, 'mentions', ()) or getattr(message, 'role_mentions', ())
                or getattr(message, 'mention_everyone', False)
                or not isinstance(message.content, str) or not 0 < len(message.content) <= 60
                or not self.started <= message.created_at.timestamp() <= now + 5
                or now - message.created_at.timestamp() > 120):
            return
        channel, author = message.channel, message.author
        if self.channels.get(channel.id, 0) > now or self.users.get(author.id, 0) > now:
            return
        if not eligible(cog, message.guild, channel, author):
            return
        # Read the same live rules as the admin preview. A failed read must not
        # reactivate a disabled built-in phrase. Keep SQLite off the event loop.
        try:
            game = configured_game(cog, channel)
            request = await asyncio.to_thread(self.resolve, message.content, channel.id, game)
        except (OSError, sqlite3.Error, ValueError):
            log.warning('Squad prompt rules unavailable; skipped message')
            return
        if request is None:
            return
        now = self.clock()
        # Route, member roles and permissions can change during the rule lookup.
        guild = message.guild
        current = guild.get_channel(channel.id)
        if (now - message.created_at.timestamp() > 120 or configured_game(cog, current) != game
                or not eligible(cog, guild, current, guild.get_member(author.id))):
            return
        # Reserve before sending; retain on uncertain failure and never retry.
        self.channels = {k: until for k, until in self.channels.items() if until > now}
        self.users = {k: until for k, until in self.users.items() if until > now}
        if channel.id in self.channels or author.id in self.users:
            return
        self.channels[channel.id] = now + self.CHANNEL_SECONDS
        self.users[author.id] = now + self.USER_SECONDS
        if request.kind == 'interest':
            prompt = '想看看今晚有沒有人一起玩嗎？先查看本遊戲已有的約局和意向卡，再決定是否揪人。'
        elif request.kind == 'join':
            prompt = '想找可以加入的約局嗎？'
        elif request.kind == 'recruit' and request.missing is not None:
            prompt = f'想把尚欠 {request.missing} 人整理成約局草稿嗎？'
        else:
            prompt = '想約一局找隊友嗎？'
        try:
            if channel.id in GAME_CHATS:
                subject = game + (' · ' + request.mode if request.mode else '')
                if request.mode:
                    prompt = '先看看有沒有合適的隊伍？也可以預覽自己的招募。'
                prompt = f'🎮 **{subject}**\n{prompt}'
            await message.reply(prompt + '\n只有發問人可以選擇。提示 10 分鐘後到期。',
                view=PromptView(cog, author.id, message.guild.id, channel.id, request=request, clock=self.clock, prompt_id=message.id),
                mention_author=False, allowed_mentions=NONE, silent=True)
        except (discord.HTTPException, OSError):
            log.warning('Squad chat prompt delivery unconfirmed; cooldown retained')

    @staticmethod
    def resolve(content, channel_id, game=None):
        return get_rules().resolve(content, channel_id, lambda text: channel_intent(text, channel_id, game))


class PromptView(SafeView):
    def __init__(self, cog, owner, guild, channel, *, request=Request('ask'), clock=time.time, expires=None, prompt_id=None):
        super().__init__(timeout=600)
        self.cog, self.owner, self.guild, self.channel = cog, owner, guild, channel
        self.request = request
        self.prompt_id = prompt_id
        if request.kind == 'interest' or request.mode:
            self.draft.label = '已有時間，開約局'
            self.draft.style = discord.ButtonStyle.secondary
            self.browse.label = '先找現有隊伍' if request.mode else '查看今晚約局與意向卡'
            self.browse.style = discord.ButtonStyle.primary
            self.clear_items()
            for button in (self.browse, self.gather, self.draft):
                self.add_item(button)
        elif request.kind == 'ask':
            self.remove_item(self.gather)
            self.add_item(self.gather)
        else:
            self.remove_item(self.gather)
        if request.kind == 'join':
            self.remove_item(self.draft)
            self.add_item(self.draft)
            self.browse.style = discord.ButtonStyle.primary
            self.draft.style = discord.ButtonStyle.secondary
        self.clock = clock
        self.expires = clock() + 600 if expires is None else expires

    async def authorize(self, i, *, with_member=False):
        from cogs.squad_plans import allowed
        if (i.user.id != self.owner or i.guild_id != self.guild or i.channel_id != self.channel
                or self.is_finished() or self.clock() >= self.expires):
            raise AccessError('denied')
        member, channel = await fresh_source(i.guild, self.owner, self.channel)
        if (self.clock() >= self.expires or not configured_game(self.cog, channel)
                or getattr(member, 'pending', False) or getattr(member, 'bot', False)
                or channel.id != self.channel
                or not allowed(SimpleNamespace(guild_id=i.guild_id, user=member, channel=channel))):
            raise AccessError('denied')
        return (member, channel) if with_member else channel

    async def denied(self, i, *, deferred=False):
        content = words(i, '提示已到期，或目前無法核對你的頻道權限。請開啟自己的 /約局。',
                       '提示已到期，或者暫時核對唔到你嘅頻道權限。請開啟自己嘅 /約局。')
        if deferred:
            await i.edit_original_response(content=content, embed=None, view=None, allowed_mentions=NONE)
        else:
            await i.response.send_message(content, ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label='先揪人，時間再夾')
    async def gather(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            channel = await self.authorize(i)
        except (AccessError, discord.HTTPException, OSError):
            await self.denied(i, deferred=True)
            return
        if channel.id in GAME_CHATS:
            from features.club_gather import preview
            await preview(self.cog, i, self, selected=configured_game(self.cog, channel), mode=self.request.mode)
            return
        from features.squad_interest_card import open_interest
        await open_interest(self.cog, i, channel, prompt_id=self.prompt_id, expires=self.expires)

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
        seed = {'game': configured_game(self.cog, channel)}
        if self.request.mode:
            seed['mode'] = self.request.label
            if self.request.mode == DOUBLE_UP:
                seed['missing'] = 1
        if self.request.missing is not None:
            seed['missing'] = self.request.missing
        await i.response.send_modal(modal_copy(i.user, PlanForm(self.cog, channel, seed=seed)))

    @discord.ui.button(label='查看今晚約局')
    async def browse(self, i, button):
        flags = getattr(getattr(i, "message", None), "flags", None)
        await i.response.defer(ephemeral=True, thinking=not getattr(flags, "ephemeral", False))
        if self.request.kind == 'interest' or self.request.mode:
            from features.squad_tonight_cards import cards_embed, current_cards, query_cards
            from features.squad_recommend import checked_rooms, visible_rooms
            try:
                channel = await self.authorize(i)
                game = configured_game(self.cog, channel)
                checked = await query_cards(self.cog, i.guild, i.user.id, channel.id, game)
                live = await checked_rooms(self.cog, i, game, self.channel)
                member, channel = await self.authorize(i, with_member=True)
                rooms = visible_rooms(self.cog, live, member)
                if configured_game(self.cog, channel) != game:
                    raise AccessError('route_changed')
                plans, interests = current_cards(self.cog, checked, self.guild, self.channel, game)
            except (AccessError, discord.HTTPException, discord.RateLimited, OSError, TimeoutError, ValueError):
                await self.denied(i, deferred=True)
                return
            view = PromptView(self.cog, self.owner, self.guild, self.channel, request=self.request,
                clock=self.clock, expires=self.expires, prompt_id=self.prompt_id)
            view.browse.label = words(i, '重新查看今晚原卡', '再睇今晚原卡')
            if plans or interests or any(r['availability'] == 'open' for r in rooms):
                view.remove_item(view.gather)
            await i.edit_original_response(content=None, embed=cards_embed(
                i, plans, interests, request=self.request, rooms=rooms),
                view=view, allowed_mentions=NONE)
            return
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
            words(i, '目前沒有核對到本頻道今晚可加入的約局。可在下方開啟私人約局草稿。',
                     '暫時未核對到本頻道今晚可加入嘅局。可以喺下面開私人約局草稿。'))
        embed.set_footer(text='截至下一個香港／台灣時間 04:00 · 名額以原卡為準 · 未代你報名')
        view = PromptView(self.cog, self.owner, self.guild, self.channel, request=self.request, clock=self.clock, expires=self.expires, prompt_id=self.prompt_id)
        view.browse.label = words(i, '重新查看今晚約局', '再睇今晚有咩局')
        await i.edit_original_response(embed=embed, view=view, allowed_mentions=NONE)
