"""Private member-card editing and active voice teammate reciprocal exchange."""
import asyncio
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass

import discord
import config
from core.private_source import Source, SourceUnavailable, fresh_access
from core.ui import SafeModal, SafeView
from features import game_ids
from features.menu_stats import run_stats

DENIED = '目前無法使用。請回到自己的會員卡，或仍在場的原招募卡重新開啟。'
ERRORS = (SourceUnavailable, discord.HTTPException, OSError, ValueError, sqlite3.Error)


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


async def open_ids(i):
    source = Source(i.user.id, i.guild_id, i.channel_id)
    await i.response.defer(ephemeral=True, thinking=True)
    view = Manage(source)
    await view.render(i)


class EditID(SafeModal, title='儲存遊戲 ID'):
    def __init__(self, manager, provider):
        super().__init__()
        self.manager, self.provider = manager, provider
        self.value = discord.ui.TextInput(label=game_ids.PROVIDERS[provider], required=False,
                                          max_length=81, placeholder='留空並儲存會刪除此平台 ID')
        self.add_item(self.value)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await self.manager.resolve(i)
            value = game_ids.validate(self.provider, self.value.value)
            await run_stats(game_ids.save, i.guild_id, i.user.id, self.provider, value)
            await self.manager.render(i, note='已儲存；此平台先前的互加同意已撤銷。' if value else '已刪除；此平台先前的互加同意已撤銷。')
        except ValueError as exc:
            await private(i, str(exc), view=None)
        except ERRORS:
            await private(i, DENIED, view=None)

    async def on_error(self, i, error):
        await private(i, DENIED, view=None)


class Manage(PrivateView):
    def __init__(self, source):
        super().__init__(timeout=300)
        self.source, self.expires = source, time.monotonic() + 300
        picker = discord.ui.Select(placeholder='選擇要編輯或刪除的平台', options=[
            discord.SelectOption(label=label, value=key) for key, label in game_ids.PROVIDERS.items()])

        async def choose(i):
            try:
                await self.resolve(i)
                provider = picker.values[0]
                if provider not in game_ids.PROVIDERS:
                    raise SourceUnavailable()
                await i.response.send_modal(EditID(self, provider))
            except ERRORS:
                await private(i, DENIED, view=None)
        picker.callback = choose
        self.add_item(picker)

    async def resolve(self, i):
        if time.monotonic() >= self.expires:
            raise SourceUnavailable()
        await own_access(i, self.source)

    async def render(self, i, note=''):
        try:
            await self.resolve(i)
            rows = await run_stats(game_ids.own, self.source.guild, self.source.owner)
            await self.resolve(i)
            body = '🎮 我的遊戲 ID（私人）\n' + '\n'.join(
                f'{label}：{escaped(rows[key][0]) if key in rows else "未設定"}'
                for key, label in game_ids.PROVIDERS.items())
            body += '\n\n只儲存你自己的 ID；僅檢查格式，未向平台驗證。選擇平台可編輯；留空儲存即可刪除。\n不會放在分享卡或傳送通知。只有同場雙方同意後，才在私人頁面互相顯示。\n儲存或刪除會撤銷該平台的互加同意；已被對方看到的資料無法收回。'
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
        if (i.guild_id != config.GUILD_ID or i.guild is None or i.guild.unavailable
                or not self.cog.bot.is_ready() or self.cog._game_id_boot != self.boot
                or session is not self.session or session.get('ended') is not None
                or (session.get('id'), session.get('destination'), session.get('message')) != self.identity
                or self.identity[1:] != (self.source.channel, self.source.message)):
            raise SourceUnavailable()
        channel = self.cog.bot.get_channel(int(self.key))
        if not isinstance(channel, discord.VoiceChannel) or channel.guild.id != self.source.guild:
            raise SourceUnavailable()
        epochs = getattr(self.cog, '_game_id_epochs', {})
        for uid in ids:
            member = i.guild.get_member(uid)
            if (member is None or member.bot or member not in channel.members
                    or getattr(getattr(member, 'voice', None), 'channel', None) != channel
                    or epochs.get((self.source.guild, uid), 0) != self.epochs.get((self.source.guild, uid), 0)):
                raise SourceUnavailable()
        return channel

    async def resolve(self, i, partner=None):
        ids = [self.source.owner] + ([partner] if partner is not None else [])
        if partner == self.source.owner:
            raise SourceUnavailable()
        self.current(i, ids)
        _, _, message = await self.source.resolve(i)
        controls = {getattr(child, 'custom_id', None) for row in message.components for child in row.children}
        if message.id != self.source.message or f'squad-game-ids:{self.identity[0]}' not in controls:
            raise SourceUnavailable()
        for uid in ids:
            await fresh_access(i.guild, uid, self.source.channel)
            member, voice = await fresh_access(i.guild, uid, int(self.key))
            if not isinstance(voice, discord.VoiceChannel) or not voice.permissions_for(member).connect:
                raise SourceUnavailable()
        return self.current(i, ids)

    def scope(self, partner):
        ids = sorted((self.source.owner, partner))
        return json.dumps([self.boot, self.identity, self.key,
                           [(uid, self.epochs.get((self.source.guild, uid), 0)) for uid in ids]], separators=(',', ':'))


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
        from core.squad_modes import voice_profile
        profile = voice_profile(ticket.cog.bot.get_channel(int(ticket.key)), ticket.session)
        self.provider = 'riot' if profile == 'tft' else ('ea' if profile in ('fc', 'fc27') else None)
        self.page = 0
        self.lock = asyncio.Lock()

    async def resolve(self, i):
        if time.monotonic() >= self.expires:
            raise SourceUnavailable()
        return await self.ticket.resolve(i, self.partner)

    async def render(self, i, *, consent=False, expected=None, withdraw=False, pair=None, selected_partner=None, selected_provider=None):
        async with self.lock:
            try:
                if selected_partner is not None:
                    await self.ticket.resolve(i, selected_partner)
                    self.partner = selected_partner
                if selected_provider is not None:
                    if selected_provider not in game_ids.PROVIDERS:
                        raise SourceUnavailable()
                    self.provider = selected_provider
                if pair is not None and pair != (self.partner, self.provider):
                    raise SourceUnavailable()
                channel = await self.resolve(i)
                status = None
                if self.partner and self.provider:
                    status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                        self.ticket.scope(self.partner), self.ticket.source.owner, self.partner,
                        self.provider, consent=consent, expected=expected, withdraw=withdraw)
                    await self.resolve(i)
                    # Authorization awaits must not retain a handle snapshot that
                    # was edited/deleted while those REST checks were in flight.
                    if status['state'] != 'changed':
                        status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                            self.ticket.scope(self.partner), self.ticket.source.owner,
                            self.partner, self.provider)
                    self.ticket.current(i, [self.ticket.source.owner, self.partner])
                body = '🤝 互加好友（私人）\n只選一位目前同場隊友及一個平台。雙方各自同意後，才可互相查看該平台 ID。\n不發私訊或通知；請對方自行開啟原招募卡的「互加好友」，選擇你及同一平台。'
                if self.partner:
                    name = escaped(i.guild.get_member(self.partner).display_name)
                    body += f'\n\n隊友：{name}'
                if self.provider:
                    body += '\n平台：' + game_ids.PROVIDERS[self.provider]
                if status:
                    state = status['state']
                    if state == 'missing':
                        body += '\n你尚未設定這個平台 ID，請先到「我的會員卡 → 管理遊戲 ID」。' if status['own_missing'] else '\n對方尚未準備好這個平台的 ID。'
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
                body += '\n\n同意最多保留 15 分鐘；離場、場次結束、重啟、ID 儲存或刪除後失效。可撤回本次同意；已看到的資料無法收回。'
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
            picker = discord.ui.Select(placeholder='選擇一位目前在場的隊友', row=0, options=[
                discord.SelectOption(label=m.display_name[:100], value=str(m.id), default=m.id == self.partner) for m in offered])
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
        provider = discord.ui.Select(placeholder='選擇 ID 平台（FC 可選 EA／PSN；TFT 選 Riot）', row=1, options=[
            discord.SelectOption(label=label, value=key, default=key == self.provider) for key, label in game_ids.PROVIDERS.items()])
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
            button('同意與這位隊友互加', confirm)
            button('撤回本次同意', withdraw)
        if len(members) > 25:
            for label, delta in [('上一頁隊友', -1), ('下一頁隊友', 1)]:
                async def page(interaction, change=delta):
                    await interaction.response.defer(ephemeral=True)
                    self.page = max(0, self.page + change)
                    await self.render(interaction)
                button(label, page, row=3)
