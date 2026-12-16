"""Source-bound Twitch subscriptions. Public cards never reveal the audience."""
import asyncio
import logging
import sqlite3

import aiohttp
import discord

import config
from core.action_guard import shared_async_lock
from core.private_source import Source, SourceUnavailable, fresh_access
from core.stream_subscriptions import identity
from core.ui import SafeView
from features import stream_center as center

log = logging.getLogger(__name__)

LIVE_HINT = '💡 想自薦開台？/menu → 社群資訊 → 直播中心 → 申請加入'


def card_footer(login, stream_id, *, ended):
    marker = f'Twitch • {login} • stream:{stream_id}'
    return marker if ended else f'{LIVE_HINT}\n{marker}'


def matches(message, author, login, stream_id):
    # Older live cards and ended cards both use the marker alone.
    footers = (card_footer(login, stream_id, ended=True), card_footer(login, stream_id, ended=False))
    return message.author.id == author and any(e.footer.text in footers for e in message.embeds)


def active(state, login, tid):
    e = state['entries'].get(login)
    return (e if state['enabled'] and e and e['enabled'] and not e.get('identity_issue')
            and (e.get('twitch_id') or identity(e.get('stream'))) == tid else None)


async def change(i, cog, *, subscribe):
    await i.response.defer(ephemeral=True, thinking=True)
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


class StreamButtons(SafeView):
    def __init__(self, *, timeout=None):
        super().__init__(timeout=timeout)

    @discord.ui.button(label='訂閱開台私訊', emoji='🔔', custom_id='stream:follow:on', style=discord.ButtonStyle.primary)
    async def subscribe(self, i, button):
        await center.guarded(i, lambda event, cog: change(event, cog, subscribe=True))

    @discord.ui.button(label='取消訂閱', custom_id='stream:follow:off')
    async def cancel(self, i, button):
        await center.guarded(i, lambda event, cog: change(event, cog, subscribe=False))


async def preferences(i, cog, page=0):
    """Only show the viewer's own saved labels, even if the source has disappeared."""
    uid = i.user.id
    if not i.user.joined_at:
        raise SourceUnavailable()
    rows = cog.store.follows.mine(i.guild_id, uid, joined_at=i.user.joined_at.timestamp())
    if not rows:
        await center.private(i, '你未有訂閱。按直播卡上的「訂閱開台私訊」，下次開台就會收到提醒。')
        return
    view = center.Actions(uid)
    page = min(page, (len(rows) - 1) // 25)
    options = [discord.SelectOption(label=login, description=f'Twitch ID · {tid}', value=tid)
               for tid, login in rows[page*25:page*25+25]]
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
    await center.private(i, f'已訂閱 {len(rows)} 個頻道。下方顯示訂閱時的帳號，選擇後即取消。', view=view)


async def deliver(cog, batch):
    """The event has been claimed. Recheck each viewer immediately before private delivery."""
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
