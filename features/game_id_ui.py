"""Private member-card editing and active voice teammate reciprocal exchange."""
import asyncio
import json
import sqlite3
import time
import uuid
from copy import copy
from dataclasses import dataclass, replace

import discord
import config
from core.private_source import Source, SourceUnavailable
from core.ui import SafeModal, SafeView
from features import game_ids
from features.member_names import account_label, plain_name
from features.menu_stats import run_stats

DENIED = '目前無法使用。請回到自己的會員卡，或仍在場的原招募卡重新開啟。'
ERRORS = (SourceUnavailable, discord.HTTPException, OSError, ValueError, sqlite3.Error)


def teammate_label(member):
    username = getattr(member, 'name', None)
    return account_label(member.display_name, username if isinstance(username, str) else '')


def escaped(value):
    return discord.utils.escape_mentions(discord.utils.escape_markdown(value))


async def private(i, content, **kwargs):
    kwargs['allowed_mentions'] = discord.AllowedMentions.none()
    if i.response.is_done():
        await i.edit_original_response(content=content, **kwargs)
    else:
        await i.response.send_message(content=content, ephemeral=True, **kwargs)


class PrivateView(SafeView):
    async def on_error(self, i, error, item):
        # Input values and ID snapshots must never reach generic exception logs.
        await private(i, DENIED, view=None)


async def own_access(i, source):
    if i.guild_id != config.GUILD_ID:
        raise SourceUnavailable()
    await source.resolve(i)


class ManageButton(discord.ui.Button):
    def __init__(self, owner):
        super().__init__(label='管理遊戲 ID', emoji='🎮', row=2)
        self.owner = owner

    async def callback(self, i):
        if i.user.id != self.owner or i.guild_id != config.GUILD_ID:
            await private(i, DENIED)
            return
        await open_ids(i)


async def open_ids(i, *, preferred=()):
    source = Source(i.user.id, i.guild_id, i.channel_id)
    await i.response.defer(ephemeral=True, thinking=True)
    view = Manage(source, preferred=preferred)
    await view.render(i)


async def open_provider(i, provider, *, exchange=None):
    # Open immediately. Authorize at submit, before changing any stored value.
    manager = exchange or Manage(Source(i.user.id, i.guild_id, i.channel_id))
    await i.response.send_modal(EditID(manager, provider, quick=True))


class EditID(SafeModal, title='儲存遊戲 ID'):
    def __init__(self, manager, provider, *, quick=False):
        super().__init__()
        self.manager, self.provider = manager, provider
        self.quick = quick
        self.pair = (manager.partner, provider) if isinstance(manager, Exchange) else None
        hint = {'riot': '例如 Player#TW', 'steam': '只填數字好友代碼',
                'ea': '輸入自己的 EA ID', 'psn': '輸入自己的 PSN Online ID'}[provider]
        self.value = discord.ui.TextInput(label=game_ids.PROVIDERS[provider], required=quick,
                                          max_length=81, placeholder=hint if quick else '留空並儲存會刪除此平台 ID')
        self.add_item(self.value)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            if self.pair:
                await self.manager.resolve(i, self.pair[0])
                if self.pair != (self.manager.partner, self.manager.provider):
                    raise SourceUnavailable()
            else:
                await self.manager.resolve(i)
            value = game_ids.validate(self.provider, self.value.value)
            if self.quick and not value:
                raise ValueError('請填寫遊戲 ID。刪除請到會員卡。')
            await run_stats(game_ids.save, i.guild_id, i.user.id, self.provider, value)
            if self.pair:
                view = Exchange(self.manager.ticket)
                await view.render(i, selected_partner=self.pair[0], selected_provider=self.provider,
                                  note='已儲存 ID，尚未同意分享。')
                return
            await self.manager.render(i, note='已儲存；此平台先前的互加同意已撤銷。' if value else '已刪除；此平台先前的互加同意已撤銷。')
        except ValueError as exc:
            await private(i, str(exc), view=None)
        except ERRORS:
            await private(i, DENIED, view=None)

    async def on_error(self, i, error):
        await private(i, DENIED, view=None)


def ordered_providers(preferred):
    return [(key, game_ids.PROVIDERS[key]) for key in dict.fromkeys((*preferred, *game_ids.PROVIDERS))]


class Manage(PrivateView):
    def __init__(self, source, *, preferred=()):
        super().__init__(timeout=300)
        self.source, self.expires = source, time.monotonic() + 300
        picker = discord.ui.Select(placeholder='選擇要編輯或刪除的平台', options=[
            discord.SelectOption(label=label, value=key) for key, label in ordered_providers(preferred)])

        async def choose(i):
            try:
                # The modal is blank and reveals/writes nothing. Avoid REST
                # before its three-second response deadline; submit defers first
                # and performs the full fresh authorization before any save.
                self.current(i)
                provider = picker.values[0]
                if provider not in game_ids.PROVIDERS:
                    raise SourceUnavailable()
                await i.response.send_modal(EditID(self, provider))
            except ERRORS:
                await private(i, DENIED, view=None)
        picker.callback = choose
        self.add_item(picker)

    def current(self, i):
        if (time.monotonic() >= self.expires or i.user.id != self.source.owner
                or i.user.bot or i.guild_id != config.GUILD_ID
                or i.guild_id != self.source.guild or i.guild is None
                or i.guild.id != self.source.guild or i.channel_id != self.source.channel):
            raise SourceUnavailable()

    async def resolve(self, i):
        self.current(i)
        await own_access(i, self.source)
        self.current(i)

    async def render(self, i, note=''):
        try:
            await self.resolve(i)
            rows = await run_stats(game_ids.own, self.source.guild, self.source.owner)
            await self.resolve(i)
            body = '🎮 我的遊戲 ID（私人）\n' + '\n'.join(
                f'{label}：{escaped(rows[key][0]) if key in rows else "未設定"}'
                for key, label in game_ids.PROVIDERS.items())
            body += '\n\n只儲存你自己的 ID；僅檢查格式，未向平台驗證。選擇平台可編輯；留空儲存即可刪除。\n儲存時不會發送通知或放在分享卡。只有同場雙方同意後，才在私人頁面互相顯示。\n儲存或刪除會撤銷該平台的互加同意；已被對方看到的資料無法收回。'
            await private(i, (note + '\n\n' if note else '') + body, view=self)
        except ERRORS:
            await private(i, DENIED, view=None)


def presence_changed(cog, guild, member):
    """Invalidate before the voice listener awaits reconciliation or storage."""
    epochs = getattr(cog, '_game_id_epochs', None)
    if epochs is None:
        epochs = cog._game_id_epochs = {}
    epochs[(guild, member)] = epochs.get((guild, member), 0) + 1


@dataclass
class Ticket:
    cog: object
    key: str
    session: dict
    source: Source
    identity: tuple
    boot: str
    epochs: dict

    @classmethod
    def create(cls, cog, key, session, i):
        if not getattr(cog, '_game_id_boot', None):
            cog._game_id_boot = uuid.uuid4().hex
        return cls(cog, key, session, Source(i.user.id, i.guild_id, i.channel_id, i.message.id),
                   (session.get('id'), session.get('destination'), session.get('message')),
                   cog._game_id_boot, dict(getattr(cog, '_game_id_epochs', {})))

    def current(self, i, ids):
        session = self.cog.state['sessions'].get(self.key)
        if (i.user.id != self.source.owner or i.user.bot
                or i.guild_id != self.source.guild or i.channel_id != self.source.channel
                or i.guild_id != config.GUILD_ID or i.guild is None
                or i.guild.id != self.source.guild or i.guild.unavailable
                or not self.cog.bot.is_ready() or self.cog._game_id_boot != self.boot
                or session is not self.session or session.get('ended') is not None
                or (session.get('id'), session.get('destination'), session.get('message')) != self.identity
                or self.identity[1:] != (self.source.channel, self.source.message)):
            raise SourceUnavailable()
        channel = self.cog.bot.get_channel(int(self.key))
        if not isinstance(channel, discord.VoiceChannel) or channel.guild.id != self.source.guild:
            raise SourceUnavailable()
        destination = i.guild.get_channel_or_thread(self.source.channel)
        if (not isinstance(destination, (discord.TextChannel, discord.Thread))
                or destination.id != self.source.channel or destination.guild.id != self.source.guild):
            raise SourceUnavailable()
        epochs = getattr(self.cog, '_game_id_epochs', {})
        for uid in ids:
            member = i.guild.get_member(uid)
            if (member is None or member.bot or member not in channel.members
                    or getattr(getattr(member, 'voice', None), 'channel', None) != channel
                    or epochs.get((self.source.guild, uid), 0) != self.epochs.get((self.source.guild, uid), 0)):
                raise SourceUnavailable()
            # Recheck known gateway changes after every blocking wait. REST
            # snapshot validation below remains required even if cache allows.
            dp, vp = destination.permissions_for(member), channel.permissions_for(member)
            if (not dp.view_channel or not dp.read_message_history
                    or not vp.view_channel or not vp.read_message_history or not vp.connect):
                raise SourceUnavailable()
        return channel

    async def resolve(self, i, partner=None):
        """One permission snapshot per operation; never reused by another click.

        Ordinary text sources need one roles fetch, two channel fetches, one
        member fetch per participant and one message fetch (six for a pair).
        Fresh roles and overwrites are bound to copied objects, not gateway state.
        """
        ids = [self.source.owner] + ([partner] if partner is not None else [])
        if partner == self.source.owner:
            raise SourceUnavailable()
        self.current(i, ids)
        try:
            values = await asyncio.gather(
                i.guild.fetch_roles(), i.guild.fetch_channel(self.source.channel),
                i.guild.fetch_channel(int(self.key)),
                *(i.guild.fetch_member(uid) for uid in ids), return_exceptions=True)
            if any(isinstance(value, BaseException) for value in values):
                raise SourceUnavailable()
            self.current(i, ids)
            roles, destination, voice, *members = values
            if (not isinstance(destination, (discord.TextChannel, discord.Thread))
                    or not isinstance(voice, discord.VoiceChannel)
                    or destination.id != self.source.channel or voice.id != int(self.key)
                    or destination.guild.id != self.source.guild or voice.guild.id != self.source.guild):
                raise SourceUnavailable()
            snapshot = copy(i.guild)
            snapshot._roles = {role.id: role for role in roles}
            destination, voice = copy(destination), copy(voice)
            destination.guild = voice.guild = snapshot
            parent = None
            if isinstance(destination, discord.Thread):
                parent = copy(await i.guild.fetch_channel(destination.parent_id))
                self.current(i, ids)
                if (not isinstance(parent, discord.TextChannel)
                        or parent.id != destination.parent_id or parent.guild.id != self.source.guild):
                    raise SourceUnavailable()
                parent.guild = snapshot
                snapshot._channels = dict(getattr(i.guild, '_channels', {}))
                snapshot._channels[parent.id] = parent
            for uid, fetched in zip(ids, members):
                if fetched.id != uid or fetched.bot or fetched.guild.id != self.source.guild:
                    raise SourceUnavailable()
                member = copy(fetched)
                member.guild = snapshot
                for channel in (destination, voice, parent):
                    if channel is not None:
                        permissions = channel.permissions_for(member)
                        if not permissions.view_channel or not permissions.read_message_history:
                            raise SourceUnavailable()
                if not voice.permissions_for(member).connect:
                    raise SourceUnavailable()
                if parent is not None and destination.is_private():
                    membership = await destination.fetch_member(uid)
                    self.current(i, ids)
                    if membership.id != uid:
                        raise SourceUnavailable()
            message = await destination.fetch_message(self.source.message)
            self.current(i, ids)
            controls = {getattr(child, 'custom_id', None) for row in message.components for child in row.children}
            if (message.id != self.source.message or message.author.id != self.cog.bot.user.id
                    or message.author.id != i.client.user.id
                    or f'squad-game-ids:{self.identity[0]}' not in controls):
                raise SourceUnavailable()
        except (discord.HTTPException, OSError) as exc:
            raise SourceUnavailable() from exc
        return self.current(i, ids)

    async def for_recipient(self, i, inviter):
        if inviter != self.source.owner or inviter == i.user.id:
            raise SourceUnavailable()
        ticket = replace(self, source=replace(self.source, owner=i.user.id))
        await ticket.resolve(i, inviter)
        return ticket

    def scope(self, partner):
        ids = sorted((self.source.owner, partner))
        return json.dumps([self.boot, self.identity, self.key,
                           [(uid, self.epochs.get((self.source.guild, uid), 0)) for uid in ids]], separators=(',', ':'))


def preferred_providers(channel, session):
    from core.squad_modes import voice_profile
    profile = voice_profile(channel, session) or session.get('game')
    return {
        'tft': ('riot',), '聯盟戰棋 TFT': ('riot',),
        'fc': ('ea', 'psn'), 'fc27': ('ea', 'psn'), 'EA SPORTS FC': ('ea', 'psn'),
        'Apex Legends': ('ea',), 'Monster Hunter': ('psn', 'steam'), 'GTA': ('psn', 'steam'),
    }.get(profile, ())


def add_id_shortcut(view, channel, session):
    choices = preferred_providers(channel, session)
    label = {'riot': '我的 Riot ID', 'ea': '我的 EA ID'}.get(choices[0]) if len(choices) == 1 else None
    item = discord.ui.Button(label=label or '我的遊戲 ID', emoji='🎮', row=2,
                             custom_id=f"squad-own-ids:{session['id']}")

    async def edit(i):
        if len(choices) == 1:
            await open_provider(i, choices[0])
        else:
            await open_ids(i, preferred=choices)

    item.callback = edit
    view.add_item(item)


async def open_exchange(cog, key, session, i):
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        ticket = Ticket.create(cog, key, session, i)
        view = Exchange(ticket)
        await view.render(i)
    except ERRORS:
        await private(i, DENIED, view=None)


class Exchange(PrivateView):
    def __init__(self, ticket):
        super().__init__(timeout=300)
        self.ticket, self.expires = ticket, time.monotonic() + 300
        self.partner = None
        self.post_game = getattr(ticket, 'post_game', False)
        channel = None if self.post_game else ticket.cog.bot.get_channel(int(ticket.key))
        self.preferred = preferred_providers(channel, ticket.session)
        self.provider = self.preferred[0] if self.preferred and self.preferred[0] in ('ea', 'riot') else None
        self.page = 0
        self.lock = asyncio.Lock()

    def current(self, i, partner=None):
        if time.monotonic() >= self.expires:
            raise SourceUnavailable()
        ids = [self.ticket.source.owner] + ([partner] if partner is not None else [])
        return self.ticket.current(i, ids)

    async def resolve(self, i, partner=None):
        self.current(i, partner)
        result = await self.ticket.resolve(i, partner)
        self.current(i, partner)
        return result

    async def render(self, i, *, consent=False, expected=None, withdraw=False, pair=None, selected_partner=None, selected_provider=None, invite=False, note=""):
        async with self.lock:
            try:
                partner = selected_partner if selected_partner is not None else self.partner
                provider = selected_provider if selected_provider is not None else self.provider
                if ((provider is not None and provider not in game_ids.PROVIDERS)
                        or (pair is not None and pair != (partner, provider))):
                    raise SourceUnavailable()
                # Validate the selected pair once, then keep it immutable while
                # this operation holds the view lock. No duplicate owner checks.
                channel = await self.resolve(i, partner)
                self.partner, self.provider = partner, provider
                status = None
                if partner and provider:
                    status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                        self.ticket.scope(partner), self.ticket.source.owner, partner,
                        provider, consent=consent, expected=expected, withdraw=withdraw)
                    self.current(i, partner)
                    # Re-read the transactional handle revisions after a consent
                    # write; edits/deletes while awaiting storage must not reveal
                    # a previous grant. Permission REST reads are not repeated.
                    if status['state'] != 'changed':
                        status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                            self.ticket.scope(partner), self.ticket.source.owner, partner, provider)
                    self.current(i, partner)
                if invite and status and (status['state'] == 'waiting' or
                        (not consent and status['state'] == 'missing' and not status['own_missing'])):
                    from features.game_id_invites import send_invite
                    note = await send_invite(i, self.ticket, partner, provider, status)
                    self.current(i, partner)
                    status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                        self.ticket.scope(partner), self.ticket.source.owner, partner, provider)
                    self.current(i, partner)
                body = '🤝 互加好友（私人）\n雙方同意後，才可互相查看所選平台 ID。只有選擇私訊邀請才會通知對方。'
                if note:
                    body += '\n' + note
                if self.partner:
                    name = plain_name(teammate_label(i.guild.get_member(self.partner)))
                    body += f'\n\n隊友：{name}'
                if self.provider:
                    body += '\n平台：' + game_ids.PROVIDERS[self.provider]
                if status:
                    state = status['state']
                    if state == 'missing':
                        body += '\n你尚未設定這個平台 ID，請按下方按鈕設定，儲存後繼續。' if status['own_missing'] else '\n對方尚未準備好這個平台的 ID。'
                    elif state == 'changed':
                        body += '\nID 已更改，未提交同意。請重新查看並確認。'
                    else:
                        body += '\n你的 ID：' + escaped(status['own'])
                        if state == 'shared':
                            body += '\n雙方已同意。隊友 ID：' + escaped(status['partner'])
                        elif state == 'waiting':
                            body += '\n你已同意，等待對方。對方同意後，按「重新查看」或重新開啟即可查看。'
                        else:
                            body += '\n請確認：只向這位隊友分享上述 ID。'
                if self.post_game:
                    body += '\n限收局後 24 小時內曾同時在場的隊友。'
                else:
                    body += '\n離場或場次結束後同意失效。'
                body += '\n同意最多保留 15 分鐘，重啟或更改 ID 後失效。可撤回同意，已查看的資料無法收回。'
                self.controls(i, channel, status)
                await private(i, body, view=self)
            except ERRORS:
                await private(i, DENIED, view=None)

    def controls(self, i, channel, status):
        self.clear_items()
        members = sorted((m for m in channel.members if not m.bot and m.id != self.ticket.source.owner), key=lambda m: m.id)
        self.page = min(self.page, max(0, (len(members)-1)//25))
        offered = members[self.page*25:(self.page+1)*25]
        if offered:
            picker = discord.ui.Select(placeholder='選擇本局隊友', row=0, options=[
                discord.SelectOption(label=teammate_label(m)[:100], value=str(m.id), default=m.id == self.partner) for m in offered])
            async def choose(interaction):
                await interaction.response.defer(ephemeral=True)
                try:
                    uid = int(picker.values[0])
                    if uid not in {m.id for m in offered}:
                        raise SourceUnavailable()
                    await self.render(interaction, selected_partner=uid)
                except ERRORS:
                    await private(interaction, DENIED, view=None)
            picker.callback = choose
            self.add_item(picker)
        provider = discord.ui.Select(placeholder='選擇 ID 平台', row=1, options=[
            discord.SelectOption(label=label, value=key, default=key == self.provider) for key, label in ordered_providers(self.preferred)])
        async def platform(interaction):
            await interaction.response.defer(ephemeral=True)
            if provider.values[0] not in game_ids.PROVIDERS:
                await private(interaction, DENIED, view=None)
                return
            await self.render(interaction, selected_provider=provider.values[0])
        provider.callback = platform
        self.add_item(provider)
        def button(label, callback, row=2):
            b = discord.ui.Button(label=label, row=row)
            b.callback = callback
            self.add_item(b)
        async def refresh(interaction):
            await interaction.response.defer(ephemeral=True)
            await self.render(interaction)
        button('重新查看', refresh)
        if status and status['state'] == 'missing' and status['own_missing']:
            pair = (self.partner, self.provider)

            async def setup(i):
                if pair != (self.partner, self.provider) or i.user.id != self.ticket.source.owner:
                    await private(i, DENIED, view=None)
                    return
                await open_provider(i, pair[1], exchange=self)

            button('設定 ' + game_ids.PROVIDERS[self.provider], setup)
        if status and status['state'] == 'missing' and not status['own_missing']:
            pair = (self.partner, self.provider)

            async def request_setup(i):
                await i.response.defer(ephemeral=True)
                await self.render(i, pair=pair, invite=True)

            button('私訊邀請對方設定 ID', request_setup)
        if status and status['state'] in ('ready', 'waiting', 'shared'):
            revisions = status['revisions']
            # Freeze the previewed pair/provider, not mutable selector state.
            pair = (self.partner, self.provider)
            async def confirm(interaction):
                await interaction.response.defer(ephemeral=True)
                if pair != (self.partner, self.provider):
                    await private(interaction, DENIED, view=None)
                    return
                await self.render(interaction, consent=True, expected=revisions, pair=pair)
            async def withdraw(interaction):
                await interaction.response.defer(ephemeral=True)
                if pair != (self.partner, self.provider):
                    await private(interaction, DENIED, view=None)
                    return
                await self.render(interaction, withdraw=True, pair=pair)
            async def invite(i):
                await i.response.defer(ephemeral=True)
                await self.render(i, consent=True, expected=revisions, pair=pair, invite=True)

            if status['state'] != 'shared':
                button('同意並私訊邀請', invite)
            button('同意與這位隊友互加', confirm)
            button('撤回本次同意', withdraw)
        if len(members) > 25:
            for label, delta in [('上一頁隊友', -1), ('下一頁隊友', 1)]:
                async def page(interaction, change=delta):
                    await interaction.response.defer(ephemeral=True)
                    self.page = max(0, self.page + change)
                    await self.render(interaction)
                button(label, page, row=3)
