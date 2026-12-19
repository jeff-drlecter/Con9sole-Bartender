"""Source-bound Twitch subscriptions. Public cards never reveal the audience."""
import asyncio
import logging
import sqlite3
import time
from collections import Counter

import aiohttp
import discord

import config
from core.action_guard import shared_async_lock
from core.private_source import Source, SourceUnavailable, fresh_access
from core.stream_subscriptions import identity
from core.ui import SafeView
from features import stream_center as center

log = logging.getLogger(__name__)

OPENING_DMS_ENABLED = False
OPENING_DM_NOTICE = '開台提醒請在 Twitch 開啟。Discord 直播區會照常顯示直播卡。'

LEGACY_HINT = '💡 想自薦開台？/menu → 社群資訊 → 直播中心 → 申請加入'

PROMO_HINT = '💡 也有 Twitch 頻道？按「自薦開台」申請宣傳。'
ZONE_LIVE_HINT = '💡 想自薦開台？在直播專區的開台卡按「我也想開台」。'
ZONE_ENDED_HINT = '💡 想自薦開台？在直播專區的收台卡按「申請加入」。'


def _marker(login, stream_id):
    return f'Twitch • {login} • stream:{stream_id}'


def card_footer(login, stream_id, *, ended, demo=False):
    # Keep the hint visible without making an ended card pass live-only checks.
    suffix = ' • 已收台' if ended else ''
    hint = '🧪 按「自薦開台」試開私人表格，不會提交正式申請。' if demo else PROMO_HINT
    return f'{hint}\n{_marker(login, stream_id)}{suffix}'


def live_footers(login, stream_id):
    marker = _marker(login, stream_id)
    return tuple(f'{hint}\n{marker}' for hint in (LEGACY_HINT, ZONE_LIVE_HINT, PROMO_HINT))


def matches(message, author, login, stream_id):
    # Receipt recovery accepts exact historic formats. Live actions are stricter.
    marker = _marker(login, stream_id)
    footers = (marker, *live_footers(login, stream_id),
               *(f'{hint}\n{marker} • 已收台' for hint in (LEGACY_HINT, ZONE_ENDED_HINT, PROMO_HINT)))
    return message.author.id == author and any(e.footer.text in footers for e in message.embeds)


def active(state, login, tid):
    e = state['entries'].get(login)
    return (e if state['enabled'] and e and e['enabled'] and not e.get('identity_issue')
            and (e.get('twitch_id') or identity(e.get('stream'))) == tid else None)


async def change(i, cog, *, subscribe):
    await i.response.defer(ephemeral=True, thinking=True)
    if subscribe and not OPENING_DMS_ENABLED:
        await center.private(i, OPENING_DM_NOTICE)
        return
    uid, gid = i.user.id, i.guild_id
    async with shared_async_lock('stream-follow', gid, uid):
        binding = cog.store.follows.card(gid, i.channel_id, i.message.id)
        if not binding or not matches(i.message, i.client.user.id, binding[1], binding[2]):
            raise ValueError('無法核對直播卡，請從直播中心查看訂閱。')
        tid, login, stream_id = binding
        if subscribe:
            member, channel, message = await Source(uid, gid, i.channel_id, i.message.id).resolve(i)
            if (member.id != uid or channel.id != i.channel_id or message.id != i.message.id
                    or not member.joined_at or not matches(message, i.client.user.id, login, stream_id)
                    or not active(cog.store.state, login, tid)):
                raise ValueError('此頻道已變更或暫停宣傳，請從最新的直播卡訂閱。')
            added = cog.store.follows.follow(gid, tid, uid, login, joined_at=member.joined_at.timestamp())
            text = ('已訂閱' if added else '你已訂閱') + f' **{login}**。下次開台會私訊你一次，請確認可接收助手私訊。'
        else:
            removed = cog.store.follows.remove(gid, uid, tid)
            text = ('已取消訂閱' if removed else '你沒有訂閱') + f' **{login}**。'
    await center.private(i, text)


def status_source(state, login, tid):
    """Return (channel, message, stream) only for a recent, reconciled poll."""
    entry = active(state, login, tid)
    if not entry or not entry['initialized'] or entry.get('pending') or 'verified_stream' not in entry:
        return
    minutes = 5 if entry['group'] == 'member' else state['partner_minutes']
    if not 0 <= time.time() - entry['last_check'] < minutes * 60 + 60:
        return
    latest = entry['verified_stream']
    if latest is None and not entry.get('stream_id') and not entry.get('message_id'):
        return state[entry['group'] + '_channel'], None, None
    stream = entry.get('stream') or {}
    if (isinstance(latest, dict) and latest.get('id') and latest['id'] == entry.get('stream_id') == stream.get('id')
            and identity(latest) == tid == identity(stream) and stream.get('user_login', '').lower() == login
            and entry.get('message_channel') and entry.get('message_id')):
        return entry['message_channel'], entry['message_id'], latest['id']


def live_card(i, cog, message, binding, channel_id, mid):
    tid, login, sid = binding
    return (message and message.id == mid and message.author.id == i.client.user.id
            and any(e.footer.text in live_footers(login, sid) for e in message.embeds)
            and cog.store.follows.card(i.guild_id, channel_id, mid) == binding
            and status_source(cog.store.state, login, tid) == (channel_id, mid, sid))


async def viewer_channel(i, channel_id, joined):
    member, channel = await fresh_access(i.guild, i.user.id, channel_id)
    if (member.id != i.user.id or channel.id != channel_id
            or not joined or member.joined_at != joined):
        raise SourceUnavailable()
    return channel


async def current_card(i, cog):
    uid, channel_id, mid = i.user.id, i.channel_id, i.message.id
    binding = cog.store.follows.card(i.guild_id, channel_id, mid)
    if not binding or not matches(i.message, i.client.user.id, binding[1], binding[2]):
        raise ValueError('直播卡已失效或未能核實，請查看最新直播卡。')
    joined = i.user.joined_at
    member, channel, message = await Source(uid, i.guild_id, channel_id, mid).resolve(i)
    if member.id != uid or member.joined_at != joined or channel.id != channel_id:
        raise SourceUnavailable()
    await viewer_channel(i, channel_id, joined)
    if (center.current(i, uid) is not cog
            or not live_card(i, cog, message, binding, channel_id, mid)):
        raise SourceUnavailable()
    return cog.store.state['entries'][binding[1]]['verified_stream']


async def apply_from_card(i, cog):
    # A modal has to be the first response. Leave time to explain a slow lookup privately.
    try:
        async with asyncio.timeout(2):
            await current_card(i, cog)
    except TimeoutError:
        raise ValueError('暫時無法核對直播卡，請在直播專區重新開啟最新的直播卡。') from None
    await center.start(i, cog)


async def plans_from_card(i, cog):
    await i.response.defer(ephemeral=True, thinking=True)
    latest = await current_card(i, cog)
    game_name = latest.get('game_name')
    if not isinstance(game_name, str) or not game_name.strip():
        raise ValueError('未能識別這場直播的遊戲，請到約局看板查看。')
    from features.stream_plans import show_game_plans
    await show_game_plans(i, game_name)


class FollowButtons(SafeView):
    """Shared controls. The hosting view owns routing and storage."""

    async def toggle(self, i, *, subscribe):
        raise NotImplementedError

    @discord.ui.button(label='訂閱開台私訊', emoji='🔔', custom_id='stream:follow:on', style=discord.ButtonStyle.primary)
    async def subscribe(self, i, button):
        await self.toggle(i, subscribe=True)

    @discord.ui.button(label='取消訂閱', custom_id='stream:follow:off')
    async def cancel(self, i, button):
        await self.toggle(i, subscribe=False)


class StreamButtons(FollowButtons):
    def __init__(self, *, timeout=None, ended=False):
        super().__init__(timeout=timeout)
        # Keep the persistent callbacks registered for buttons on existing cards.
        if timeout is not None and not OPENING_DMS_ENABLED:
            self.remove_item(self.subscribe)
            self.remove_item(self.cancel)
        if ended:
            self.remove_item(self.apply)
            self.remove_item(self.plans)
        else:
            # CenterPanel registers this ID once for restarts and older workers.
            self.remove_item(self.apply_at_center)

    @discord.ui.button(label='自薦開台', emoji='📺', custom_id='stream:center:apply', style=center.BRAND)
    async def apply_at_center(self, i, button):
        # This starts the viewer's own application. Never reopen a live action.
        await center.guarded(i, center.start)

    async def toggle(self, i, *, subscribe):
        await center.guarded(i, lambda event, cog: change(event, cog, subscribe=subscribe))

    @discord.ui.button(label='自薦開台', emoji='📺', custom_id='stream:live:apply')
    async def apply(self, i, button):
        await center.guarded(i, apply_from_card)

    @discord.ui.button(label='同遊戲約局', custom_id='stream:live:plans')
    async def plans(self, i, button):
        await center.guarded(i, plans_from_card)


async def visible_statuses(i, cog, rows):
    """Share a fresh permission check per channel on this page only."""
    sources = {}
    for tid, login in rows:
        source = status_source(cog.store.state, login, tid)
        if source:
            sources.setdefault(source[0], []).append((tid, login, source))
    joined = i.user.joined_at
    candidates = {}
    verified = set()
    unavailable = (SourceUnavailable, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError)

    async def check(channel_id, items):
        try:
            channel = await viewer_channel(i, channel_id, joined)
            for tid, login, source in items:
                _, mid, sid = source
                if mid:
                    try:
                        message = await channel.fetch_message(mid)
                    except unavailable:
                        continue
                    if not live_card(i, cog, message, (tid, login, sid), channel_id, mid):
                        continue
                candidates[tid] = source
        except unavailable:
            return

    async def recheck(channel_id):
        try:
            await viewer_channel(i, channel_id, joined)
            return channel_id
        except unavailable:
            return None

    try:
        async with asyncio.timeout(5):
            await asyncio.gather(*(check(cid, items) for cid, items in sources.items()))
            # Fetching other cards can take seconds. Never publish first-pass evidence alone.
            channels = {source[0] for source in candidates.values()}
            verified = set(await asyncio.gather(*(recheck(cid) for cid in channels)))
    except TimeoutError:
        pass  # Missing source evidence must not prevent opting out.
    if center.current(i, i.user.id) is not cog:
        raise ValueError(center.STALE)
    return {tid: ('🔴 直播中' if candidates[tid][2] else '未開台') for tid, login in rows
            if tid in candidates and candidates[tid][0] in verified
            and candidates[tid] == status_source(cog.store.state, login, tid)}


async def preferences(i, cog, page=0):
    """Only show the viewer's own saved labels, even if the source has disappeared."""
    uid = i.user.id
    if not i.user.joined_at:
        raise SourceUnavailable()
    rows = cog.store.follows.mine(i.guild_id, uid, joined_at=i.user.joined_at.timestamp())
    if not rows:
        text = ('你未有訂閱。按直播卡上的「訂閱開台私訊」，下次開台就會收到提醒。'
                if OPENING_DMS_ENABLED else OPENING_DM_NOTICE)
        await center.private(i, text)
        return
    await i.response.defer(ephemeral=True, thinking=True)
    view = center.Actions(uid)
    page = min(page, (len(rows) - 1) // 25)
    items = rows[page*25:page*25+25]
    statuses = await visible_statuses(i, cog, items)
    options = [discord.SelectOption(label=login, description=f'Twitch ID · {tid}', value=tid)
               for tid, login in items]
    select = discord.ui.Select(placeholder='選擇要取消訂閱的頻道', options=options, row=0)

    async def cancel(event, service):
        await event.response.defer(ephemeral=True, thinking=True)
        tid = select.values[0]
        if tid not in {o.value for o in options}:
            raise ValueError(center.STALE)
        async with shared_async_lock('stream-follow', event.guild_id, uid):
            service.store.follows.remove(event.guild_id, uid, tid)
        await center.private(event, '已取消此台的開台私訊。')

    select.callback = lambda event: center.guarded(event, cancel, owner=uid)
    view.add_item(select)
    for delta, label in [(-1, '上一頁'), (1, '下一頁')]:
        if 0 <= (page + delta)*25 < len(rows):
            async def move(event, service, dest=page+delta):
                await preferences(event, service, dest)
            view.add(label, move, row=1)
    lines = [f'**我的追蹤** · 已訂閱 {len(rows)} 個頻道 · 第 {page + 1} 頁',
             '以下為訂閱時的帳號及最近一次檢查結果。從選單選擇頻道即取消訂閱。']
    if not OPENING_DMS_ENABLED:
        lines.insert(1, OPENING_DM_NOTICE)
    counts = Counter(login for _, login in rows)
    for tid, login in items:
        label = f'`{login}`'
        if counts[login] > 1:
            label += f' (ID {tid})'
        lines.append(f"{label} · {statuses.get(tid, '狀態未能核實')}")
    await center.private(i, '\n'.join(lines), view=view)


async def deliver(cog, batch):
    """The event has been claimed. Recheck each viewer immediately before private delivery."""
    if not OPENING_DMS_ENABLED:
        return
    guild = cog.bot.get_guild(batch.guild)
    if not guild or guild.id != batch.guild or batch.guild != config.GUILD_ID or not cog.store.follows.claim(batch):
        return

    async def one(uid, since):
        try:
            member, channel = await fresh_access(guild, uid, batch.channel)
            if (member.id != uid or channel.id != batch.channel
                    or not member.joined_at or member.joined_at.timestamp() > since):
                return
            message = await channel.fetch_message(batch.message)
            if message.id != batch.message or not matches(message, cog.bot.user.id, batch.login, batch.stream):
                return
            e = active(cog.store.state, batch.login, batch.twitch)
            if (not e or e.get('stream_id') != batch.stream or e.get('message_id') != batch.message
                    or e.get('message_channel') != batch.channel
                    or not cog.store.follows.current(batch, uid, since)):
                return
            link = f'https://discord.com/channels/{batch.guild}/{batch.channel}/{batch.message}'
            await member.send(f'🔴 你訂閱的 **{batch.login}** 開台了！\n查看直播卡或取消訂閱：<{link}>',
                              allowed_mentions=center.NONE)
        except (SourceUnavailable, discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, sqlite3.Error):
            # Includes blocked DMs and uncertain results. Never fall back to a public mention.
            log.info('Twitch private reminder skipped or unconfirmed')

    for offset in range(0, len(batch.viewers), 4):
        await asyncio.gather(*(one(*row) for row in batch.viewers[offset:offset + 4]))
