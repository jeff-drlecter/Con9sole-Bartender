"""Private member-card editing and active voice teammate reciprocal exchange."""
import asyncio
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from copy import copy

import discord
import config
from core.private_source import Source, SourceUnavailable
from core.ui import SafeModal, SafeView
from features import game_ids, game_tag, steam_profiles as steam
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
        if provider == 'steam':
            self.value = discord.ui.TextInput(
                label='Steam 好友代碼、SteamID64 或個人檔案網址', required=False, max_length=150,
                placeholder='儲存時會查詢 Steam 公開檔案。勿填登入資料。留空刪除。')
        else:
            self.value = discord.ui.TextInput(label=game_ids.PROVIDERS[provider], required=False,
                                              max_length=81, placeholder='留空並儲存會刪除此平台 ID')
        self.add_item(self.value)

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            await self.manager.resolve(i)
            raw = self.value.value.strip()
            link = expected = None
            if self.provider == 'steam' and raw:
                submitted = steam.parse(raw)
                expected = await run_stats(game_ids.steam_version, i.guild_id, i.user.id)
                (_, value), link = await game_tag.resolve(('steam', submitted))
                await self.manager.resolve(i)
            else:
                value = game_ids.validate(self.provider, raw)
            await run_stats(game_ids.save, i.guild_id, i.user.id, self.provider, value,
                            checked=bool(link), expected_steam=expected)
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

    def extra_controls(self, extras, rows):
        for item in list(self.children)[1:]:
            self.remove_item(item)
        if not extras:
            return
        accounts = {token: (provider, value) for token, provider, value in extras}
        picker = discord.ui.Select(placeholder='選擇其他帳號以切換或移除', row=1, options=[
            discord.SelectOption(label=f'{provider.upper()} · {value}', value=token)
            for token, (provider, value) in accounts.items()])

        async def choose(i):
            await i.response.defer(ephemeral=True, thinking=True)
            try:
                await self.resolve(i)
                token = picker.values[0]
                if token not in accounts:
                    raise SourceUnavailable()
                provider, value = accounts[token]
                expected = rows.get(provider, (None, None))[1]
                current = await run_stats(game_ids.alternates, self.source.guild, self.source.owner)
                await self.resolve(i)
                if (token, provider, value) not in current:
                    raise SourceUnavailable()
                controls = PrivateView(timeout=180)

                def action(label, promote):
                    button = discord.ui.Button(label=label)

                    async def update(inter):
                        await inter.response.defer(ephemeral=True, thinking=True)
                        try:
                            await self.resolve(inter)
                            changed = await run_stats(game_ids.manage_alternate, self.source.guild,
                                                      self.source.owner, token, promote, expected)
                            await self.render(inter, note='已更新。' if changed else '資料已變更，請重新選擇。')
                        except ERRORS:
                            await private(inter, DENIED, view=None)
                    button.callback = update
                    controls.add_item(button)

                action('設為主帳號', True)
                action('移除此帳號', False)
                await private(i, f'{provider.upper()} · {escaped(value)}\n切換後原主帳號會保留，並撤銷此平台的互加同意。', view=controls)
            except ERRORS:
                await private(i, DENIED, view=None)
        picker.callback = choose
        self.add_item(picker)

    async def render(self, i, note=''):
        try:
            await self.resolve(i)
            rows = await run_stats(game_ids.own, self.source.guild, self.source.owner)
            link = None
            if 'steam' in rows:
                link = await run_stats(game_ids.own_steam_link, self.source.guild, self.source.owner, rows['steam'][1])
            extras = await run_stats(game_ids.alternates, self.source.guild, self.source.owner)
            await self.resolve(i)
            self.extra_controls(extras, rows)
            note = (note + '\n' if note else '') + (
                '此處只編輯主帳號，其他帳號可從下方選單切換或移除。\n'
                '在留 game-tag 頻道登記的 ID 會公開，刪除私人資料不會移除已發出的卡片。')
            body = '🎮 我的遊戲 ID（私人）\n' + '\n'.join(
                f'{label}：{escaped(rows[key][0]) if key in rows else "未設定"}'
                + (f' · [Steam 個人檔案](<{link}>)' if link and key == 'steam' else '')
                for key, label in game_ids.PROVIDERS.items())
            body += '\n\n請填自己的 ID。儲存 Steam 時會查詢官方公開檔案，僅相符時附上連結，不代表已驗證本人。其他平台只檢查格式。留空儲存即可刪除。\n不會放在分享卡或傳送通知。只有同場雙方同意後，才在私人頁面互相顯示。\n儲存或刪除會撤銷該平台的互加同意；已被對方看到的資料無法收回。'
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

    async def render(self, i, *, consent=False, expected=None, withdraw=False, pair=None, selected_partner=None, selected_provider=None):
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
                            if status.get('partner_link'):
                                body += f" · [Steam 個人檔案](<{status['partner_link']}>)"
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
