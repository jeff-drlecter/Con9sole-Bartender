"""FC automatic voice cards require a fresh, private room-owner confirmation.

Intent exists only during the confirmation callback. Restart, old buttons and
background retries cannot reconstruct it. Durable delivery receipts remain the
single authority on once consumption and uncertain sends.
"""
from __future__ import annotations

import re
import time

import discord

import config
from core.action_guard import shared_async_lock
from core.ui import SafeView
from features import squad_interest, tempvc_storage, voice_invites
from features.menu_stats import run_stats
from features.game_routing import route_table, voice_destination
from features.squad_game_chat import reserved_channel


def requires_confirmation(channel, session):
    # Planned sessions retain their separately reviewed reminder workflow.
    if session.get('plan_id') or session.get('voice_invite', {}).get('plan'):
        return False
    if reserved_channel(channel):
        from core.squad_modes import category_game
        if category_game(channel) in ('', 'EA SPORTS FC'):
            return True
    labels = [getattr(getattr(channel, 'category', None), 'name', ''),
              session.get('game', ''), session.get('last_game_label', ''),
              session.get('interest_topic', {}).get('label', ''),
              session.get('last_interest_topic', {}).get('label', '')]
    return bool(session.get('fc_notification_gate') or session.get('profile') == 'fc'
                or any(re.search(r'(?<![a-z])fc(?:\s*\d+)?(?![a-z])', str(label), re.I)
                       for label in labels))


def source(cog, key, session):
    from cogs.squad_cards import interest_topic
    value = interest_topic(cog.bot.get_channel(int(key)), session)
    return (session.get('id'), session.get('destination'), session.get('message'),
            value['id'] if value else None, session.get('profile'), session.get('game'),
            session.get('mode'), session.get('missing'))


class NotifyConfirmation(SafeView):
    def __init__(self, cog, key, session, owner):
        super().__init__(timeout=120)
        self.cog, self.key, self.session, self.owner = cog, key, session, owner
        self.source = source(cog, key, session)
        self.presence = voice_invites.presence_token(cog, int(key))
        self.expires = time.monotonic() + 120
        self.recipients = ()
        self.used = False
        self.active = False

    def valid(self):
        cog, session = self.cog, self.session
        channel = cog.bot.get_channel(int(self.key))
        from features.squad_plans import PlanBook
        plans = cog.bot.get_cog('SquadPlans')
        book = getattr(plans, 'book', None)
        if (reserved_channel(channel)
                and voice_destination(channel, route_table(cog.state.get('settings') or {})) != self.source[1]):
            return False
        if isinstance(book, PlanBook) and book.for_voice(int(self.key)):
            return False
        return bool(time.monotonic() < self.expires and cog.bot.is_ready()
                    and cog.state['sessions'].get(self.key) is session
                    and session.get('ended') is None and session.get('message') and self.source[3]
                    and not session.get('missing_card') and not session.get('share_waiting')
                    and requires_confirmation(channel, session)
                    and source(cog, self.key, session) == self.source
                    and voice_invites.presence_token(cog, int(self.key)) == self.presence
                    and channel and channel.guild.id == config.GUILD_ID
                    and self.owner in {m.id for m in channel.members if not m.bot}
                    and tempvc_storage.creator_id(channel.id) == self.owner
                    and self.member_allowed(getattr(self, 'owner_member', None)
                                            or channel.guild.get_member(self.owner), owner=True))

    def member_allowed(self, member, *, owner=False):
        """Both current gateway data and the latest REST snapshot must allow access.

        Evaluate both cached and fetched member role assignments against both
        channel/role snapshots: a deny or missing cache entry never becomes a grant.
        No awaits here, so a change observed during earlier requests is checked at
        the last checkpoint rather than hidden by an older channel object.
        """
        if member is None or member.bot:
            return False
        voice = self.cog.bot.get_channel(int(self.key))
        destination = self.cog.bot.get_channel(self.source[1])
        if voice is None or destination is None:
            return False
        cached = voice.guild.get_member(member.id)
        if cached is None or cached.bot:
            return False
        pairs = [(voice, destination)]
        if hasattr(self, 'voice'):
            pairs.append((self.voice, self.destination))
        for current_voice, current_destination in pairs:
            for actor in (member, cached):
                vp = current_voice.permissions_for(actor)
                dp = current_destination.permissions_for(actor)
                if not (vp.view_channel and vp.connect and dp.view_channel
                        and (not owner or dp.read_message_history)):
                    return False
        return True

    async def refresh_permissions(self):
        """One bounded role/channel/owner refresh per reserve or delivery batch."""
        if not self.valid():
            return False
        try:
            # fetch_guild supplies current roles. fetch_channel alone would retain
            # cached role permissions even when its overwrites were freshly read.
            guild = await self.cog.bot.fetch_guild(config.GUILD_ID)
            voice = await guild.fetch_channel(int(self.key))
            destination = await guild.fetch_channel(self.source[1])
            member = await guild.fetch_member(self.owner)
        except discord.HTTPException:
            return False
        if (not isinstance(voice, discord.VoiceChannel)
                or not isinstance(destination, discord.TextChannel)
                or guild.id != config.GUILD_ID or voice.guild.id != config.GUILD_ID
                or destination.guild.id != config.GUILD_ID
                or member is None or member.id != self.owner or member.bot):
            return False
        self.voice, self.destination, self.owner_member = voice, destination, member
        return self.valid()

    async def authorize(self, interaction):
        if (interaction.guild is None or interaction.user.id != self.owner or interaction.user.bot
                or interaction.guild_id != config.GUILD_ID
                or interaction.channel_id != self.source[1]
                or not await self.refresh_permissions()):
            return None
        try:
            message = await self.destination.fetch_message(self.source[2])
        except discord.HTTPException:
            return None
        if (not self.valid() or message.author.id != self.cog.bot.user.id
                or message.id != self.source[2]):
            return None
        return self.voice, self.destination

    async def eligible(self, voice, destination):
        ids = await run_stats(squad_interest.unreserved_members, self.source[0], self.source[3])
        present = {m.id for m in self.cog.bot.get_channel(int(self.key)).members if not m.bot}
        eligible = []
        for uid in ids:
            try:
                member = await voice.guild.fetch_member(uid)
            except discord.HTTPException:
                continue
            if member is None or member.bot or uid in present:
                continue
            if self.member_allowed(member):
                eligible.append(uid)
        return tuple(eligible)

    @discord.ui.button(label='確認通知隊友', style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = False
        async with self.cog.lock:
            if not self.used and await self.authorize(interaction):
                self.used = True
                async with shared_async_lock('subscription-delivery', config.GUILD_ID, self.session['id']):
                    self.active = True
                    try:
                        result = await self.cog._notify_interested_locked(
                            self.cog.bot.get_channel(int(self.key)), self.session, fc_confirmation=self)
                    finally:
                        self.active = False
        self.stop()
        if not result:
            text = '未確認送出通知；房主、名單或場次可能已改變，或已有處理紀錄。請重新開啟「通知隊友」核對；本局不會自動重發。'
        elif result['status'] == 'uncertain':
            text = f"已確認送出 {result['sent']} 位；其餘發送結果未明。已保留收據，本局不會自動重發，請管理員核對。"
        elif result['status'] in {'failed', 'stopped'}:
            text = f"已確認送出 {result['sent']} 位；處理失敗。已保留收據，本局不會自動重發，請管理員核對。"
        else:
            text = f"已確認送出 {result['sent']} 位隊友的通知；同一局不會重複通知。"
            if not result['sent']:
                text = '沒有送出通知；收件資格已改變。已保留處理收據，本局不會自動重發。'
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def open_confirmation(cog, key, session, interaction):
    await interaction.response.defer(ephemeral=True, thinking=True)
    view = NotifyConfirmation(cog, key, session, interaction.user.id)
    async with cog.lock:
        # Only the canonical public card can open a new private confirmation.
        context = (await view.authorize(interaction)
                   if getattr(interaction.message, 'id', None) == view.source[2] else None)
        if context:
            view.recipients = await view.eligible(*context)
        if not context or not view.valid():
            view.stop()
            await interaction.followup.send('只限仍在房內的現行房主，從本局原招募卡通知隊友。',
                                            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
    count = len(view.recipients)
    if not count:
        view.stop()
    await interaction.followup.send(
        f'目前可通知 {count} 位隊友。確認後才會使用本局通知及「下次叫我」登記；取消或關閉不會通知。'
        if count else '目前可通知 0 位隊友；本局可能已處理，或沒有符合條件的登記。沒有發出通知。',
        view=view if count else None, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
