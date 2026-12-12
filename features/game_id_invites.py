"""Explicit one-recipient invitations. Only a fresh private response may reveal an ID."""
import asyncio
import time
from types import SimpleNamespace

import discord

from core.private_source import SourceUnavailable
from features import game_ids
from features.game_id_ui import ERRORS, PrivateView, escaped, private, teammate_label
from features.member_names import plain_name
from features.menu_stats import run_stats


async def send_invite(i, ticket, partner, provider, status):
    actor = ticket.source.owner
    guild = ticket.source.guild
    if not await run_stats(game_ids.reserve_invite, guild, actor, partner):
        return '已達邀請冷卻限制，未重發。可請隊友從原卡互加。'
    latest = await run_stats(game_ids.exchange, guild, ticket.scope(partner), actor, partner, provider)
    ticket.current(i, [actor, partner])
    if latest != status:
        return '同意狀態已變更，未發送邀請。'
    recipient = i.guild.get_member(partner)
    content = f'🤝 {plain_name(teammate_label(i.user))} 想與你互加好友（{game_ids.PROVIDERS[provider]}）。'
    if latest['state'] == 'missing' and not latest['own_missing']:
        # With no recipient ID there is no pair of revisions to consent to yet.
        view = discord.ui.View(timeout=None)
        view.add_item(source_link(ticket.source))
        content += '\n請從原卡按「互加好友」，選擇隊友及平台，再設定 ID。雙方尚未互相分享 ID。'
    elif latest['state'] == 'waiting' and latest['expires'] > time.time():
        view = Invitation(ticket, partner, provider, status['revisions'], status['expires'])
        content += (f'\n同意後，雙方可查看彼此在俱樂部儲存的此平台 ID。邀請將於 <t:{int(view.deadline)}:R> 到期。'
                    '\n可從原卡撤回同意。已查看的資料無法收回。')
    else:
        return '邀請已失效，未發送。'
    try:
        await recipient.send(content, view=view, allowed_mentions=discord.AllowedMentions.none(),
                             suppress_embeds=True)
    except (discord.HTTPException, OSError):
        return '未能確認私訊送達，請隊友從原卡互加。系統不會自動重發。'
    if latest['state'] == 'missing':
        return '已私訊邀請隊友設定 ID。雙方仍需個別同意分享。'
    return '已私訊邀請這位隊友。對方同意後，請按「重新查看」。'


def source_link(source):
    return discord.ui.Button(label='查看原卡',
        url=f'https://discord.com/channels/{source.guild}/{source.channel}/{source.message}')


class Invitation(PrivateView):
    def __init__(self, ticket, recipient, provider, revisions, expires):
        self.deadline = min(expires, getattr(ticket, 'deadline', expires))
        super().__init__(timeout=max(1, self.deadline - time.time()))
        self.ticket, self.recipient, self.provider = ticket, recipient, provider
        self.revisions, self.expires = revisions, expires
        self.lock = asyncio.Lock()
        self.add_item(source_link(ticket.source))

    @discord.ui.button(label='同意互加', style=discord.ButtonStyle.primary)
    async def accept(self, i, button):
        await self.respond(i, True)

    @discord.ui.button(label='稍後再說')
    async def skip(self, i, button):
        await self.respond(i, False)

    async def respond(self, i, accept):
        await i.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            if i.guild_id is not None or i.user.id != self.recipient or i.user.bot or self.is_finished():
                await private(i, '此邀請無法使用。')
                return
            if not accept:
                self.stop()
                await private(i, '已略過，未分享 ID。之後可從原卡互加。')
                return
            try:
                result = await self.accept_current(i)
            except ERRORS:
                await private(i, '邀請已失效或無法核對原卡，請回到原卡重新確認。')
                return
            self.stop()
            await private(i, '雙方已同意。隊友 ID：' + escaped(result['partner']))

    async def accept_current(self, i):
        # The DM supplies only the actor. All authorization comes from the
        # original session, guild and message, including current permissions.
        source = self.ticket.source
        guild = i.client.get_guild(source.guild)
        if not guild or time.time() >= self.deadline:
            raise SourceUnavailable()
        member = guild.get_member(self.recipient)
        if not member or member.bot:
            raise SourceUnavailable()
        context = SimpleNamespace(user=member, client=i.client, guild=guild, guild_id=guild.id,
            channel=guild.get_channel_or_thread(source.channel), channel_id=source.channel,
            message=SimpleNamespace(id=source.message))
        ticket = await self.ticket.for_recipient(context, source.owner)
        args = (source.guild, ticket.scope(source.owner), self.recipient, source.owner, self.provider)
        result = await run_stats(game_ids.exchange, *args, consent=True,
                                 expected=self.revisions, invited_until=self.expires)
        ticket.current(context, [self.recipient, source.owner])
        if result['state'] != 'shared':
            raise SourceUnavailable()
        latest = await run_stats(game_ids.exchange, *args)
        ticket.current(context, [self.recipient, source.owner])
        if latest != result or time.time() >= self.deadline:
            raise SourceUnavailable()
        return latest
