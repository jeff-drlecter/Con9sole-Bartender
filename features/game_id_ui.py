"""Private member-card editing and card-bound reciprocal teammate exchange."""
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
from features import game_ids, game_tag, steam_profiles as steam
from features import game_id_options as options, session_friend_codes, steam_search
from features.member_names import account_label, plain_name
from features.menu_stats import run_stats
from features.menu_actions import is_private_component

DENIED = '目前無法使用。請回到自己的會員卡、原招募卡或本局紀念票重新開啟。'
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
    member, channel, message = await source.resolve(i)
    if source.message is not None and (
            member.id != source.owner or channel.id != source.channel or not message
            or message.id != source.message or not any(
                (getattr(child, 'custom_id', None) or '').startswith('squad-own-ids:')
                for row in message.components for child in row.children)):
        raise SourceUnavailable()
    return game_ids.membership_key(member)


class ManageButton(discord.ui.Button):
    def __init__(self, owner):
        super().__init__(label='管理遊戲 ID', emoji='🎮', row=2)
        self.owner = owner

    async def callback(self, i):
        if i.user.id != self.owner or i.guild_id != config.GUILD_ID:
            await private(i, DENIED)
            return
        await open_ids(i)


async def open_provider(i, provider, *, message_id=None):
    # Blank modal only. Reauthorize on submit and never overwrite an existing account.
    manager = Manage(Source(i.user.id, i.guild_id, i.channel_id, message_id))
    await i.response.send_modal(EditID(manager, provider, quick=True))


async def open_ids(i, *, preferred=(), message_id=None):
    source = Source(i.user.id, i.guild_id, i.channel_id, message_id)
    await i.response.defer(ephemeral=True, thinking=True)
    view = Manage(source, preferred=preferred)
    await view.render(i)


class SearchNeeded(Exception):
    """Keep lookup failure distinct from storage and permission errors."""


class EditID(SafeModal, title='儲存遊戲 ID'):
    def __init__(self, manager, provider, *, pair=None, quick=False):
        super().__init__()
        self.manager, self.provider, self.pair = manager, provider, pair
        self.quick = quick or pair is not None
        if provider == options.TEMP:
            self.title = '填寫本局好友碼'
            self.value = discord.ui.TextInput(label=options.TEMP_LABEL, required=True, max_length=10,
                                              placeholder='例如 1234-5678，最多保留 15 分鐘，不存入會員卡')
        elif provider == 'steam':
            self.value = discord.ui.TextInput(
                label='Steam 好友代碼、SteamID64、網址或玩家名稱', required=self.quick, max_length=150,
                placeholder='玩家名稱只提供搜尋連結。勿填登入資料。' + ('' if self.quick else '留空刪除。'))
        else:
            field = options.FIELDS.get(provider)
            hint = field.hint if field else {'riot': '例如 Player#TW', 'ea': '請填 EA ID', 'psn': '請填 PSN Online ID'}[provider]
            self.value = discord.ui.TextInput(label=game_ids.PROVIDERS[provider], required=self.quick,
                                              max_length=81, placeholder=hint + ('' if self.quick else '。留空刪除。'))
        self.add_item(self.value)

    async def authorize(self, i):
        if self.pair is None:
            return await self.manager.resolve(i)
        await self.manager.resolve(i, self.pair[0])
        if self.pair != (self.manager.partner, self.manager.provider):
            raise SourceUnavailable()

    async def offer_search(self, i, name):
        async def resume(click):
            view = Exchange(self.manager.ticket)
            await view.render(click, selected_partner=self.pair[0], selected_provider='steam',
                              note='已存入私人會員卡，尚未同意分享。')
        search = steam_search.Search(i.user.id, i.channel_id, name, self.authorize, self.manager.expires,
                                     resume=resume if self.pair else None)
        await search.offer(i)

    async def store(self, i):
        await self.authorize(i)
        raw = self.value.value.strip()
        if self.quick and not raw:
            raise ValueError('請填寫 ID。要刪除已儲存的帳號，請到會員卡。')
        if self.provider == options.TEMP:
            session_friend_codes.exchange(self.manager.ticket, self.pair[0], submit=raw)
            return raw
        link = expected = None
        if self.provider == 'steam' and raw:
            expected = await run_stats(game_ids.steam_version, i.guild_id, i.user.id)
            try:
                submitted = steam.parse(raw)
                (_, value), link = await game_tag.resolve(('steam', submitted))
            except ValueError:
                name = steam.search_name(raw) or game_tag.search_term(raw)
                if name:
                    raise SearchNeeded(name) from None
                raise
            await self.authorize(i)
        else:
            value = game_ids.validate(self.provider, raw)
        await run_stats(game_ids.save, i.guild_id, i.user.id, self.provider, value,
                        checked=bool(link), expected_steam=expected, create_only=self.quick)
        return value

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            if self.pair:
                async with self.manager.lock:
                    await self.store(i)
                view = Exchange(self.manager.ticket)
                note = '已填寫本局好友碼' if self.provider == options.TEMP else '已存入私人會員卡'
                await view.render(i, selected_partner=self.pair[0], selected_provider=self.provider,
                                  note=note + '，尚未同意分享。')
                return
            value = await self.store(i)
            await self.manager.render(i, note='已儲存；此平台先前的互加同意已撤銷。' if value else '已刪除；此平台先前的互加同意已撤銷。')
        except SearchNeeded as exc:
            try:
                await self.offer_search(i, exc.args[0])
            except ERRORS:
                await private(i, DENIED, view=None)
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
        joined = await own_access(i, self.source)
        self.current(i)
        return joined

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

    def visibility_controls(self, rows, states, joined):
        # Each rendered menu captures immutable account and publication versions.
        choices = {}
        for provider, (value, revision) in rows.items():
            if provider not in game_ids.PROVIDERS:
                continue
            rev, version, public = states.get(provider, (None, None, False))
            if rev != revision:
                version, public = None, False
            choices[provider] = (value, revision, version, public)
        if not choices or not joined:
            return
        picker = discord.ui.Select(row=2, placeholder='設定會員卡公開 ID（逐個平台）', options=[
            discord.SelectOption(label=game_ids.PROVIDERS[key], value=key,
                                 description='已公開 · 選擇以收起' if item[3] else '私人 · 選擇以公開')
            for key, item in choices.items()])

        async def authorize(click):
            if not is_private_component(click) or await self.resolve(click) != joined:
                raise SourceUnavailable()

        async def choose(click):
            provider = picker.values[0]
            await click.response.defer(ephemeral=True, thinking=True)
            try:
                await authorize(click)
                if provider not in choices:
                    raise SourceUnavailable()
                value, revision, version, public = choices[provider]
                controls = PrivateView(timeout=120)
                button = discord.ui.Button(label='確認收起' if public else '確認公開',
                                           style=discord.ButtonStyle.primary)

                async def decide(inter, confirmed):
                    try:
                        self.current(inter)
                        if (controls.is_finished() or not is_private_component(inter)
                                or inter.message.id != receipt.id):
                            raise SourceUnavailable()
                        # Claim this private confirmation before the first await.
                        # Update it in place so a cancelled prompt has no live buttons.
                        controls.stop()
                        await inter.response.defer()
                        await authorize(inter)
                        note = '已取消，沒有變更。'
                        if confirmed:
                            changed = await run_stats(game_ids.set_visibility, self.source.guild,
                                                      self.source.owner, joined, provider, revision,
                                                      version, not public)
                            note = '已收起。' if public else '已公開，會員可用這個 ID 加你為好友。'
                            if not changed:
                                note = '設定已變更，請重新選擇。'
                        await self.render(inter, note=note)
                    except ERRORS:
                        await private(inter, DENIED, view=None)

                button.callback = lambda inter: decide(inter, True)
                back = discord.ui.Button(label='取消')
                back.callback = lambda inter: decide(inter, False)
                controls.add_item(button)
                controls.add_item(back)
                explanation = ('收起後，日後查閱不再顯示。已送出的卡片和截圖仍會保留。' if public else
                               '公開後，俱樂部會員查看你的會員卡就能看到這個 ID，無需同場或互相同意。')
                receipt = await click.edit_original_response(
                    content=f'🎮 {game_ids.PROVIDERS[provider]}　`{value}`\n{explanation}不會發送通知。',
                    view=controls, allowed_mentions=discord.AllowedMentions.none())
            except ERRORS:
                await private(click, DENIED, view=None)
        picker.callback = choose
        self.add_item(picker)

    async def render(self, i, note=''):
        try:
            joined = await self.resolve(i)
            rows = await run_stats(game_ids.own, self.source.guild, self.source.owner)
            link = None
            if 'steam' in rows:
                link = await run_stats(game_ids.own_steam_link, self.source.guild, self.source.owner, rows['steam'][1])
            extras = await run_stats(game_ids.alternates, self.source.guild, self.source.owner)
            states = await run_stats(game_ids.visibility, self.source.guild, self.source.owner, joined) if joined else {}
            if await self.resolve(i) != joined:
                raise SourceUnavailable()
            self.extra_controls(extras, rows)
            self.visibility_controls(rows, states, joined)
            note = (note + '\n\n' if note else '') + (
                '只展示你選擇公開的主帳號。其他帳號可從下方選單切換或移除。\n'
                '留 game-tag 頻道的登記卡會公開該次 ID，收起或刪除不會移除舊卡。')
            lines = []
            for key, label in game_ids.PROVIDERS.items():
                if key not in rows:
                    continue
                value, revision = rows[key]
                rev, _, public = states.get(key, (None, None, False))
                status = '公開' if public and rev == revision else '私人'
                suffix = f' · [Steam 個人檔案](<{link}>)' if link and key == 'steam' else ''
                lines.append(f'{status} · {label}：{escaped(value)}{suffix}')
            body = '🎮 我的遊戲 ID（私人）\n' + '\n'.join(lines)
            if rows and not joined:
                body += '\n暫時無法核對入會時間，請稍後重新開啟以設定公開 ID。'
            if not rows:
                body += '尚未登記。請從下方選單選擇遊戲或平台。'
            body += ('\n\n請填自己的 ID。儲存 Steam 時會查詢官方公開檔案，僅相符時附上連結，不代表已驗證本人。其他平台只檢查格式。留空儲存即可刪除。'
                     '\n預設私人。選擇「設定會員卡公開 ID」後，逐個平台確認。私人 ID 只供同場雙方同意互加後查看。'
                     '\n重新儲存、刪除或切換主帳號會取消該平台的公開設定及互加同意。不會傳送通知。')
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
    if profile in ('Monster Hunter', 'GTA'):
        return ('psn', 'steam')
    return tuple(k for k in options.recommend(channel, session).keys if k in game_ids.PROVIDERS)


def add_id_shortcut(view, channel, session):
    choices = preferred_providers(channel, session)
    label = {'riot': '我的 Riot ID', 'ea': '我的 EA ID'}.get(choices[0]) if len(choices) == 1 else None
    item = discord.ui.Button(label=label or '我的遊戲 ID', emoji='🎮', row=2,
                             custom_id=f"squad-own-ids:{session['id']}")

    async def edit(i):
        if (session.get('ended') is not None or session.get('message') != i.message.id
                or session.get('destination') != i.channel_id or i.guild_id != config.GUILD_ID or i.user.bot):
            await private(i, DENIED)
            return
        if len(choices) == 1:
            await open_provider(i, choices[0], message_id=i.message.id)
        else:
            await open_ids(i, preferred=choices, message_id=i.message.id)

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
        self.recommendation = self.recommend(channel)
        self.provider = self.recommendation.default
        self.labels = dict(game_ids.PROVIDERS)
        if options.TEMP in self.recommendation.keys:
            self.labels[options.TEMP] = options.TEMP_LABEL
        self.page = 0
        self.lock = asyncio.Lock()

    def recommend(self, channel):
        # Never scope a live-only code to a closed card, or infer a game from the text channel.
        result = options.recommend(None if self.post_game else channel, self.ticket.session)
        if self.post_game and options.TEMP in result.keys:
            return options.Recommendation(tuple(k for k in result.keys if k != options.TEMP))
        return result

    def current(self, i, partner=None):
        if time.monotonic() >= self.expires:
            raise SourceUnavailable()
        ids = [self.ticket.source.owner] + ([partner] if partner is not None else [])
        channel = self.ticket.current(i, ids)
        if self.recommend(channel) != self.recommendation:
            raise SourceUnavailable()
        return channel

    async def resolve(self, i, partner=None):
        self.current(i, partner)
        result = await self.ticket.resolve(i, partner)
        self.current(i, partner)
        return result

    async def render(self, i, *, consent=False, expected=None, withdraw=False, pair=None, selected_partner=None, selected_provider=None, note="", invite=False):
        async with self.lock:
            try:
                partner = selected_partner if selected_partner is not None else self.partner
                provider = selected_provider if selected_provider is not None else self.provider
                if ((provider is not None and provider not in self.labels)
                        or (pair is not None and pair != (partner, provider))):
                    raise SourceUnavailable()
                # Validate the selected pair once, then keep it immutable while
                # this operation holds the view lock. No duplicate owner checks.
                channel = await self.resolve(i, partner)
                self.partner, self.provider = partner, provider
                configured = await run_stats(game_ids.configured, self.ticket.source.guild, self.ticket.source.owner)
                self.current(i, partner)
                status = None
                if partner and provider == options.TEMP:
                    status = session_friend_codes.exchange(self.ticket, partner, consent=consent,
                                                           expected=expected, withdraw=withdraw)
                elif partner and provider:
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
                    if invite and ((consent and status['state'] == 'waiting' and status['revisions'] == expected) or
                            (not consent and status['state'] == 'missing' and not status['own_missing'])):
                        from features.game_id_invites import send_invite
                        note = await send_invite(i, self.ticket, partner, provider, status)
                        self.current(i, partner)
                        status = await run_stats(game_ids.exchange, self.ticket.source.guild,
                            self.ticket.scope(partner), self.ticket.source.owner, partner, provider)
                        self.current(i, partner)
                body = '🤝 互加好友（私人）\n'
                if note:
                    body += note + '\n'
                if self.recommendation.keys:
                    body += self.recommendation.hint + '\n'
                    for key in self.recommendation.keys:
                        flag = '🕒 本局限定' if key == options.TEMP else ('🟢 已設定' if key in configured else '⚪ 未設定')
                        body += f'{flag} · {self.labels[key]}\n'
                    body += '\n'
                body += '請雙方在原卡選擇彼此及同一種 ID。雙方同意後才會顯示。'
                if provider != options.TEMP:
                    body += '只有選擇私訊邀請才會通知對方。'
                if self.partner:
                    name = plain_name(teammate_label(i.guild.get_member(self.partner)))
                    body += f'\n\n隊友：{name}'
                if self.provider:
                    body += '\n已選：' + self.labels[self.provider]
                    if self.provider not in self.recommendation.keys:
                        body += ' · ' + ('你已設定' if self.provider in configured else '你尚未設定')
                    if not partner and self.provider == options.TEMP:
                        body += '\n請先選擇一位隊友，再填寫本局好友碼。'
                if status:
                    state = status['state']
                    if state == 'missing':
                        if status['own_missing']:
                            body += '\n請按下方按鈕填寫，填寫後仍需另行同意。'
                        else:
                            body += '\n對方尚未準備好這個平台的 ID。'
                            if 'own' in status:
                                body += '\n你的好友碼：' + escaped(status['own'])
                    elif state == 'changed':
                        body += '\nID 已更改，本次操作未執行。請重新查看並確認。'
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
                if self.post_game:
                    body += '\n\n限收局後 24 小時內曾同時在場的隊友，雙方須重新同意。'
                else:
                    body += '\n\n離場或收局後同意失效。'
                body += '同意最多保留 15 分鐘，重啟後失效。已看到的資料無法收回。'
                if provider == options.TEMP:
                    body += '撤回會清除雙方本次的好友碼。'
                else:
                    body += '修改或刪除 ID 會撤銷同意。'
                self.controls(i, channel, status, configured)
                await private(i, body, view=self)
            except ERRORS:
                await private(i, DENIED, view=None)

    def controls(self, i, channel, status, configured):
        self.clear_items()
        members = sorted((m for m in channel.members if not m.bot and m.id != self.ticket.source.owner), key=lambda m: m.id)
        self.page = min(self.page, max(0, (len(members)-1)//25))
        offered = members[self.page*25:(self.page+1)*25]
        if offered:
            picker = discord.ui.Select(placeholder='選擇本局隊友' if self.post_game else '選擇一位目前在場的隊友', row=0, options=[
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
        ordered = dict.fromkeys((*self.recommendation.keys, *self.labels))
        provider = discord.ui.Select(placeholder='選擇互加方式', row=1, options=[
            discord.SelectOption(label=self.labels[key], value=key, default=key == self.provider,
                                 description='僅限本局' if key == options.TEMP else
                                 ('你已設定' if key in configured else '你尚未設定'))
            for key in ordered])
        async def platform(interaction):
            await interaction.response.defer(ephemeral=True)
            if provider.values[0] not in self.labels:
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
        if (status and status['state'] == 'missing') or (
                not self.partner and self.provider in game_ids.PROVIDERS and self.provider not in configured):
            pair = (self.partner, self.provider)
            if not status or status['own_missing']:
                async def setup(interaction):
                    try:
                        self.current(interaction, pair[0])
                        if pair != (self.partner, self.provider):
                            raise SourceUnavailable()
                        await interaction.response.send_modal(EditID(self, pair[1], pair=pair))
                    except ERRORS:
                        await private(interaction, DENIED, view=None)
                button('填寫本局好友碼' if pair[1] == options.TEMP else '設定 ' + self.labels[pair[1]], setup)
            elif self.provider == options.TEMP:
                revisions = status['revisions']
                async def clear(interaction):
                    await interaction.response.defer(ephemeral=True)
                    await self.render(interaction, withdraw=True, expected=revisions, pair=pair)
                button('撤回本次同意', clear)
            else:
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
                await self.render(interaction, withdraw=True, expected=revisions, pair=pair)
            if self.provider != options.TEMP and status['state'] != 'shared':
                async def invite(i):
                    await i.response.defer(ephemeral=True)
                    await self.render(i, consent=True, expected=revisions, pair=pair, invite=True)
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
