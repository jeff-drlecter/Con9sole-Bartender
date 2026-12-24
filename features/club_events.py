"""Opt-in weekly plan templates. No calendar jobs or enrolment on browse."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace

import discord

import config
from cogs.squad_plans import NONE, allowed, can_read, game_hint, squad_channel
from core import squad_modes
from core.ui import SafeView
from features.community_outcomes import test_channel
from features.plan_browse_ui import words
from features.plan_delivery import options
from features.plan_delivery_ui import Draft
from features.plan_services import AccessError, fresh_source, source
from features.squad_game_chat import routed_chat_label
from features.squad_plans import ACTIVE, HK, confirmed


@dataclass(frozen=True)
class Template:
    weekday: int
    label: str
    channel_id: int
    game: str
    mode: str
    capacity: int | None
    style: str | None = None


# Pin the current routes; e.g. older FC categories share the same game hint.
WEEKLY = (
    Template(2, '週三 · TFT 雙人搭檔', 1580883346966183936,
             squad_modes.TFT, squad_modes.DOUBLE_UP, 2),
    Template(4, '週五 · FC Clubs', config.FC_WELCOME_PILOT_CHANNEL_ID,
             squad_modes.GAME_LABELS['fc'], squad_modes.MODE_PRESETS['fc'][0], None),
    Template(5, '週六 · 魔物獵人新手同行', 1345409820802547794,
             'Monster Hunter', '新手同行', 4, 'beginner'),
)


def next_slot(now, weekday, *, monthly=False):
    """21:00 Hong Kong, strictly in the future. Monthly uses the first occurrence."""
    local = datetime.fromtimestamp(now, HK)
    start = local.replace(hour=21, minute=0, second=0, microsecond=0)
    start += timedelta(days=(weekday - start.weekday()) % 7)
    if start <= local:
        start += timedelta(days=7)
    while monthly and start.day > 7:
        start += timedelta(days=7)
    return start


def matches(plan, event, start):
    if (plan['guild'] != config.GUILD_ID or plan['channel'] != event.channel_id
            or plan['start'] != start or plan['status'] not in ACTIVE | {'posting'}
            or any(plan.get(k) for k in ('instant', 'analytics_test', 'test', 'is_test'))):
        return False
    mode = plan['mode'].casefold()
    if event.game == squad_modes.TFT:
        return '雙人搭檔' in mode or 'double up' in mode
    if event.game == squad_modes.GAME_LABELS['fc']:
        return ('clubs' in mode or '球會' in mode) and 'rush' not in mode
    return '新手同行' in mode or plan.get('play_style') == 'beginner'


def eligible(i, member, channel, event, *, cog=None):
    actor = SimpleNamespace(guild_id=i.guild_id, user=member)
    return (squad_channel(channel, cog) and channel.id == event.channel_id
            and bool(routed_chat_label(channel)) and not test_channel(channel)
            and game_hint(channel) == event.game and can_read(actor, channel)
            and allowed(actor, channel) and allowed(i, channel)
            and channel.permissions_for(i.guild.me).is_superset(
                discord.Permissions(view_channel=True, send_messages=True,
                                    read_message_history=True, embed_links=True)))


async def check_slot(cog, i, event, start):
    """Only a freshly readable, bot-authored original can become a shortcut."""
    plan = next((p for p in cog.book.all() if matches(p, event, start)), None)
    if plan:
        member, channel = await source(cog, i.guild, i.user.id, plan)
    else:
        member, channel = await fresh_source(i.guild, i.user.id, event.channel_id)
    if not eligible(i, member, channel, event, cog=cog) or start <= cog.book.clock():
        raise AccessError('stale')
    # If this changed during REST reads, never present an unchecked replacement.
    current = next((p for p in cog.book.all() if matches(p, event, start)), None)
    if current != plan or (plan and (plan.get('unavailable') or plan['status'] == 'posting')):
        raise AccessError('changed')
    if plan:
        full = plan.get('capacity') is not None and plan['party'] + len(confirmed(plan)) >= plan['capacity']
        status = '已開局' if plan['status'] == 'live' else '已滿' if full else '招募中'
        url = f"https://discord.com/channels/{i.guild_id}/{channel.id}/{plan['message']}"
        await i.edit_original_response(
            content=f'同一時段已有約局（{status}） · [查看原卡]({url})', view=None, allowed_mentions=NONE)
        return None
    return member, channel


async def lookup(cog, i, event, start):
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        return await check_slot(cog, i, event, start)
    except (AccessError, discord.HTTPException, OSError):
        await i.edit_original_response(content=words(i,
            '無法核對時段、頻道權限或原卡。請重新開啟活動頁。', '核對唔到時段、頻道權限或原卡。請再開活動頁。'),
            view=None, allowed_mentions=NONE)
        return None


# Only bridge simultaneous confirmations in this process. The PlanBook owns
# persisted postings, including uncertain sends, across restarts.
_confirming = set()


class EventDraft(Draft):
    def __init__(self, cog, channel, member, event, start):
        self.event = event
        data = dict(game=event.game, mode=event.mode, start=start, party=1,
                    capacity=event.capacity, instant=False, play_style=event.style)
        super().__init__(cog, channel, member, data, options(1, event.capacity, auto=False, notices=False))
        self.assembly_host = False
        self.pre_create = self.check_slot_before_write

    def check_slot_before_write(self, channel, start):
        if (channel.id != self.event.channel_id or game_hint(channel) != self.event.game
                or not routed_chat_label(channel)
                or start != self.data['start'] or start <= self.cog.book.clock()
                or any(matches(p, self.event, start) for p in self.cog.book.all())):
            raise ValueError('時段已變更或已有約局，請重新開啟活動提案查看。')

    @discord.ui.button(label='確認發起', style=discord.ButtonStyle.success)
    async def publish(self, i, button):
        if not await self.interaction_check(i):
            return
        key = self.channel.id, self.data['start']
        if key in _confirming:
            await i.response.send_message('此時段正在確認中，請稍後再查看原卡。', ephemeral=True)
            return
        preview = dict(self.data), dict(self.settings), self.assembly_host
        rank, context = getattr(self, 'recruit_rank', None), self.team_context
        _confirming.add(key)
        try:
            if await lookup(self.cog, i, self.event, self.data['start']):
                if (self.used or self.is_finished() or preview != (self.data, self.settings, self.assembly_host)
                        or getattr(self, 'rank_busy', False) or rank is not getattr(self, 'recruit_rank', None)
                        or context is not self.team_context):
                    await i.edit_original_response(content='草稿已關閉或有變更，請重新確認。', view=None)
                    return
                # Keep the normal single-use guard, form validation and posting lock.
                await super().publish(i, button)
        finally:
            _confirming.discard(key)


async def open_events(cog, i):
    if not can_read(i) or i.user.bot:
        await i.response.send_message('請完成驗證，並在可查看的社群文字頻道使用。', ephemeral=True)
        return
    owner = i.user.id
    now = cog.book.clock()
    view = SafeView(timeout=180)
    for event in (*WEEKLY, None):
        when = next_slot(now, event.weekday if event else 6, monthly=event is None)
        label = event.label if event else '每月首個週日 · 獨立遊戲試玩'
        button = discord.ui.Button(label=f'{when:%m月%d日} {label}', row=len(view.children))

        async def choose(click, event=event, start=int(when.timestamp())):
            if (click.user.id != owner or not can_read(click) or click.user.bot
                    or start <= cog.book.clock() or view.is_finished()):
                await click.response.send_message('請重新開啟自己的活動頁。', ephemeral=True)
                return
            if event is None:
                from features.club_showcase import open_playtest
                await open_playtest(click)
                return
            result = await lookup(cog, click, event, start)
            if result:
                member, channel = result
                draft = EventDraft(cog, channel, member, event, start)
                await click.edit_original_response(content=draft.summary(), view=draft, allowed_mentions=NONE)

        button.callback = choose
        view.add_item(button)
    await i.response.send_message(words(i,
        '**建議時段 · 香港時間 21:00**\n日期僅供參考，未必已有活動。選擇遊戲可查看原卡或開啟私人草稿，確認後才發布。試玩請到開發者專區查看。瀏覽不會報名。',
        '**建議時段 · 香港時間 21:00**\n日期只供參考，未必已經有活動。揀遊戲可以睇原卡或開私人草稿，確認後先發布。試玩請去開發者專區睇。瀏覽唔會報名。'),
        view=view, ephemeral=True, allowed_mentions=NONE)
