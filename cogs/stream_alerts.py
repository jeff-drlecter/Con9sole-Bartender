"""Twitch stream alerts, separate from the existing Twitch chat relay."""
from __future__ import annotations
from core.delivery_health import record, safe_snapshot

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from features import stream_center as center, stream_follows
from core.stream_subscriptions import identity
from core.stream_classification import classify, refresh_observed
from core.permissions import is_server_admin
from core.private_source import Source, SourceUnavailable
from core.storage_paths import DATA_DIR
from core.twitch_alerts import AlertStore, default_state, normalize_login, transition
from core.ui import SafeView, SafeModal

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()


def same_session_vod(entry, response):
    """Require a matching Twitch archive and the existing start-time sanity check."""
    stream = entry['stream']
    broadcaster = identity(stream)
    sid = entry.get('stream_id')
    videos = response.get('data') if isinstance(response, dict) else None
    if (not broadcaster or entry.get('twitch_id') not in (None, '', broadcaster)
            or not isinstance(sid, str) or not re.fullmatch(r'[1-9][0-9]{0,24}', sid)
            or stream.get('id') != sid or not isinstance(videos, list) or len(videos) != 1):
        return None
    video = videos[0]
    if (not isinstance(video, dict) or video.get('type') != 'archive'
            or video.get('stream_id') != sid or video.get('user_id') != broadcaster):
        return None
    vid = video.get('id')
    if (not isinstance(vid, str) or not re.fullmatch(r'[1-9][0-9]{0,24}', vid)
            or video.get('url') != 'https://www.twitch.tv/videos/' + vid):
        return None
    try:
        created = datetime.fromisoformat(video['created_at'].replace('Z', '+00:00'))
        started = datetime.fromisoformat(entry['started_at'].replace('Z', '+00:00'))
    except (ValueError, AttributeError, KeyError, TypeError):
        return None
    if created.tzinfo and started.tzinfo and abs((created - started).total_seconds()) <= 1800:
        return video['url']
    return None


class TwitchAPI:
    def __init__(self, session, client_id, secret):
        self.session, self.client_id, self.secret = session, client_id, secret
        self.token, self.expires, self.validate_at, self.blocked_until = '', 0, 0, 0
        self.requests = 0

    async def request(self, method, url, **kwargs):
        if time.time() < self.blocked_until:
            raise RuntimeError('Twitch cooldown')
        self.requests += 1
        async with self.session.request(method, url, allow_redirects=False, **kwargs) as response:
            if response.status == 429:
                try:
                    reset = float(response.headers.get('Ratelimit-Reset', 0))
                    retry = float(response.headers.get('Retry-After', 60))
                except ValueError:
                    reset, retry = 0, 60
                self.blocked_until = max(time.time() + max(retry, 60), reset)
            if response.status != 200:
                # Do not include response bodies, headers, URLs or tokens in exceptions.
                raise RuntimeError(f'Twitch HTTP {response.status}')
            data = await response.json()
            if not isinstance(data, dict):
                raise RuntimeError('Invalid Twitch response')
            return data

    async def access_token(self):
        now = time.time()
        if self.token and now >= self.validate_at:
            try:
                validated = await self.request('GET', 'https://id.twitch.tv/oauth2/validate',
                                               headers={'Authorization': 'OAuth ' + self.token})
                if validated.get('client_id') != self.client_id:
                    raise RuntimeError('Unexpected Twitch client')
                self.validate_at = now + 3600
            except RuntimeError as exc:
                if str(exc) != 'Twitch HTTP 401':
                    raise
                self.token = ''
        if not self.token or now >= self.expires:
            data = await self.request('POST', 'https://id.twitch.tv/oauth2/token', data={
                'client_id': self.client_id, 'client_secret': self.secret,
                'grant_type': 'client_credentials'})
            if not data.get('access_token') or not isinstance(data.get('expires_in'), int) or data['expires_in'] <= 120:
                raise RuntimeError('Invalid Twitch token response')
            self.token = data['access_token']
            self.expires = now + max(0, data['expires_in'] - 120)
            self.validate_at = now  # Validate new tokens before first use.
            return await self.access_token()
        return self.token

    async def get(self, path, params):
        for attempt in range(2):
            token = await self.access_token()
            try:
                result = await self.request('GET', 'https://api.twitch.tv/helix/' + path,
                    params=params, headers={'Client-ID': self.client_id, 'Authorization': 'Bearer ' + token})
            except RuntimeError as exc:
                if str(exc) == 'Twitch HTTP 401' and attempt == 0:
                    self.token = ''
                    continue
                raise
            if not isinstance(result.get('data'), list):
                raise RuntimeError('Invalid Twitch data array')
            return result
        raise RuntimeError('Twitch authorization failed')

    async def streams(self, logins):
        # Explicit first=100 prevents a truncated first page being mistaken for offline.
        streams = {}
        cursor, seen = None, set()
        for _ in range(5):
            params = [('first', '100')] + [('user_login', x) for x in logins]
            if cursor:
                params.append(('after', cursor))
            result = await self.get('streams', params)
            for stream in result['data']:
                if not all(stream.get(key) for key in ('id', 'user_login', 'started_at')):
                    raise RuntimeError('Incomplete Twitch stream')
                name = stream['user_login'].lower()
                if name not in logins:
                    raise RuntimeError('Unexpected Twitch stream')
                datetime.fromisoformat(stream['started_at'].replace('Z', '+00:00'))
                if not identity(stream) or (name in streams and
                        (stream['id'], stream['user_id']) != (streams[name]['id'], streams[name]['user_id'])):
                    raise RuntimeError('Inconsistent Twitch stream identity')
                # A stream can repeat between pages. Do not classify conflicting display names.
                if name in streams and streams[name].get('user_name') != stream.get('user_name'):
                    stream = dict(stream, user_name=None)
                streams[name] = stream
            cursor = result.get('pagination', {}).get('cursor')
            if not result['data'] or not cursor:
                # A renamed account can appear under two logins across pages. Reject
                # ambiguous snapshots before any card, classification or offline transition.
                for key in ('user_id', 'id'):
                    if len({item[key] for item in streams.values()}) != len(streams):
                        raise RuntimeError('Conflicting Twitch stream owners')
                return streams
            if cursor in seen:
                raise RuntimeError('Repeated Twitch pagination cursor')
            seen.add(cursor)
        raise RuntimeError('Twitch pagination safety limit exceeded')


async def authorized(inter):
    if inter.guild_id == config.GUILD_ID and is_server_admin(inter.user):
        return True
    if not inter.response.is_done():
        await inter.response.send_message('需要本伺服器管理權限。', ephemeral=True)
    else:
        await inter.followup.send('需要本伺服器管理權限。', ephemeral=True)
    return False


class AdminView(SafeView):
    async def interaction_check(self, inter):
        return await authorized(inter)


class StreamSelect(discord.ui.Select):
    def __init__(self, view):
        self.owner = view
        rows = list(view.cog.store.state['entries'].items())[view.page * 25:(view.page + 1) * 25]
        super().__init__(placeholder='選擇直播主', options=[discord.SelectOption(
            label=login, value=login, description=('成員' if e['group'] == 'member' else '友台') +
            (' · 啟用' if e['enabled'] else ' · 停用'), default=login == view.selected) for login, e in rows])

    async def callback(self, inter):
        await self.owner.cog.show(inter, self.values[0], self.owner.page)


class AddStream(SafeModal, title='新增 Twitch 直播主'):
    login = discord.ui.TextInput(label='Twitch 帳號或網址', max_length=80)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    async def on_submit(self, inter):
        if not await authorized(inter):
            return
        await inter.response.defer(ephemeral=True)
        try:
            login = normalize_login(str(self.login))
            if not self.cog.api:
                raise ValueError('Twitch 憑證未準備好。')
            async with self.cog.lock:
                tid, display = await center.lookup(self.cog, login)
                group = classify(display)
                if not group:
                    raise ValueError('無法核對 Twitch 顯示名稱，未新增帳號。')
                self.cog.store.add(login, group, twitch_id=tid)
        except (ValueError, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            text = str(exc) if isinstance(exc, ValueError) else '暫時無法核對 Twitch，未新增帳號。'
            await inter.followup.send(text, ephemeral=True, allowed_mentions=NONE)
            return
        kind = '成員台' if group == 'member' else '友台'
        await inter.followup.send(f'已新增 **{login}**（{kind}）。首次檢查唔補發現有直播。', ephemeral=True, allowed_mentions=NONE)
        await self.cog.show(inter, login)


class RemoveStream(AdminView):
    def __init__(self, cog, login):
        super().__init__(timeout=120)
        self.cog, self.login = cog, login
        self.version = center.version(cog.store.state['entries'].get(login))

    @discord.ui.button(label='確認移除直播主', style=discord.ButtonStyle.danger)
    async def confirm(self, inter, button):
        await inter.response.defer()
        async with self.cog.lock:
            if not center.fresh_admin(inter, self.cog, self.login, self.version):
                return await inter.edit_original_response(content=center.STALE, view=None)
            center.change(self.cog, center.apps.admin_remove, self.login)
        await inter.edit_original_response(content=f'已移除 {self.login}；現有通知卡保留。', view=None)


class Cadence(discord.ui.Select):
    def __init__(self, cog):
        self.cog = cog
        super().__init__(placeholder='友台檢查頻率', options=[discord.SelectOption(label=f'友台每 {n} 分鐘',
            value=str(n), default=cog.store.state['partner_minutes'] == n) for n in (30, 60, 120)])

    async def callback(self, inter):
        await inter.response.defer()
        async with self.cog.lock:
            self.cog.store.state['partner_minutes'] = int(self.values[0])
            self.cog.store.save()
        await self.cog.show(inter)


class StreamAdmin(AdminView):
    def __init__(self, cog, selected=None, page=0):
        super().__init__(timeout=300)
        self.cog, self.selected = cog, selected
        self.version = center.version(cog.store.state['entries'].get(selected))
        self.page = min(max(0, page), max(0, (len(cog.store.state['entries']) - 1) // 25))
        if cog.store.state['entries']:
            self.add_item(StreamSelect(self))
        self.add_item(Cadence(cog))
        for child in self.children:
            if getattr(child, 'custom_id', '') in ('stream:toggle', 'stream:group', 'stream:remove'):
                child.disabled = selected not in cog.store.state['entries']

    @discord.ui.button(label='新增直播主', row=2)
    async def add(self, inter, button):
        await inter.response.send_modal(AddStream(self.cog))

    @discord.ui.button(label='啟用／停用帳號', custom_id='stream:toggle', row=2)
    async def toggle(self, inter, button):
        await inter.response.defer()
        async with self.cog.lock:
            e = self.cog.store.state['entries'].get(self.selected)
            if e and center.fresh_admin(inter, self.cog, self.selected, self.version):
                if e.get('identity_issue') and not e['enabled']:
                    try:
                        tid, _ = await center.lookup(self.cog, self.selected)
                        if tid != e.get('twitch_id'):
                            raise ValueError(center.STALE)
                    except (RuntimeError, ValueError, aiohttp.ClientError, asyncio.TimeoutError):
                        return await center.private(inter, "頻道身分仍未能核實，維持暫停。")
                    e.pop('identity_issue', None)
                e['enabled'] = not e['enabled']
                e['initialized'], e['last_check'] = False, 0  # Resume silently, never backfill.
                e['pending'] = None
                self.cog.store.save()
        await self.cog.show(inter, self.selected, self.page)

    @discord.ui.button(label='轉換成員／友台', custom_id='stream:group', row=2)
    async def group(self, inter, button):
        await inter.response.defer()
        async with self.cog.lock:
            e = self.cog.store.state['entries'].get(self.selected)
            if e and center.fresh_admin(inter, self.cog, self.selected, self.version):
                e['group'] = 'partner' if e['group'] == 'member' else 'member'
                # Existing session card stays in its original channel until offline.
                self.cog.store.save()
        await self.cog.show(inter, self.selected, self.page)

    @discord.ui.button(label='移除帳號', style=discord.ButtonStyle.danger, custom_id='stream:remove', row=2)
    async def remove(self, inter, button):
        if not center.fresh_admin(inter, self.cog, self.selected, self.version):
            return await self.cog.show(inter)
        await inter.response.send_message(f'移除 **{self.selected}**？之後可重新新增。',
            view=RemoveStream(self.cog, self.selected), ephemeral=True)

    @discord.ui.button(label='暫停／恢復通知', row=3)
    async def delivery(self, inter, button):
        await inter.response.defer()
        async with self.cog.lock:
            s = self.cog.store.state
            if not s['enabled'] and not self.cog.api:
                await inter.followup.send('Twitch 憑證未準備好，未啟用。', ephemeral=True)
                return
            s['enabled'] = not s['enabled']
            for e in s['entries'].values():
                e['initialized'], e['last_check'], e['pending'] = False, 0, None
            self.cog.store.save()
        await self.cog.show(inter, self.selected, self.page)

    @discord.ui.button(label='配對會員', row=3)
    async def pair(self, inter, button):
        if not center.fresh_admin(inter, self.cog, self.selected, self.version):
            return await center.private(inter, '請重新選擇要配對的直播主。')
        await center.guarded(inter, lambda i, c: center.pairing(i, c, self.selected), admin=True)

    @discord.ui.button(label='審核申請', row=3)
    async def requests(self, inter, button):
        await center.guarded(inter, center.queue, admin=True)

    @discord.ui.button(label='友台待核對', row=3)
    async def health(self, inter, button):
        await center.guarded(inter, center.partner_review, admin=True)

    @discord.ui.button(label='建立自薦入口', row=4)
    async def create_center(self, inter, button):
        await center.guarded(inter, center.publish, admin=True)

    @discord.ui.button(label='上一頁', row=4)
    async def previous(self, inter, button):
        await self.cog.show(inter, page=self.page - 1)

    @discord.ui.button(label='下一頁／重新整理', row=4)
    async def next_page(self, inter, button):
        count = len(self.cog.store.state['entries'])
        await self.cog.show(inter, page=(self.page + 1) if count > (self.page + 1) * 25 else 0)


class StreamPanel(AdminView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label='管理直播名單', emoji='📺', custom_id='stream:admin:open')
    async def open(self, inter, button):
        cog = inter.client.get_cog('StreamAlerts')
        if cog is None:
            await inter.response.send_message('直播通知暫時未能使用，請稍後再試。', ephemeral=True)
            return
        await cog.menu_entry(inter)


class StreamAlerts(commands.Cog):
    def __init__(self, bot):
        self.bot, self.lock = bot, asyncio.Lock()
        self.store, self.session, self.api = None, None, None
        self.last_error = ''
        self.last_success = 0
        self.preview_times = {}
        self.review_checks = {}

    async def cog_load(self):
        self.store = AlertStore(DATA_DIR / 'twitch_alerts.sqlite3', os.getenv('TWITCH_ALERT_BOOTSTRAP', ''))
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        client, secret = os.getenv('TWITCH_CLIENT_ID', ''), os.getenv('TWITCH_CLIENT_SECRET', '')
        if client and secret:
            self.api = TwitchAPI(self.session, client, secret)
        self.panel_view = StreamPanel()
        self.bot.add_view(self.panel_view)
        self.center_view = center.CenterPanel()
        self.bot.add_view(self.center_view)
        self.follow_view = stream_follows.StreamButtons()
        self.bot.add_view(self.follow_view)
        self.poll.start()

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if member.guild.id == config.GUILD_ID and not member.bot:
            from core.action_guard import shared_async_lock
            async with shared_async_lock('stream-follow', member.guild.id, member.id):
                self.store.follows.remove(member.guild.id, member.id)
            async with self.lock:
                center.departure(self, member.id)

    async def cog_unload(self):
        self.follow_view.stop()
        self.center_view.stop()
        self.panel_view.stop()
        task = self.poll.get_task()
        self.poll.cancel()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        if self.session:
            await self.session.close()

    def observe(self, key, result, **kwargs):
        try:
            record(self.store, key, result, **kwargs)
        except Exception:
            self.health_write_failed = True

    def health_snapshot(self):
        rows, bad = safe_snapshot(self.store)
        # Receipt evidence survives even when observation writes failed. Reading
        # it must not clear, retry, or reconstruct a successful delivery time.
        if self.store:
            for login, entry in self.store.state['entries'].items():
                if entry.get('pending'):
                    key = 'account:'+login
                    rows[key] = {**rows.get(key, {}), 'result': 'uncertain', 'pending': True}
        return dict(collection=bool(self.api), preview=False,
                    delivery=bool(self.store and self.store.state['enabled']),
                    observations=rows, read_error=bad or getattr(self, 'health_write_failed', False))

    def channel(self, group):
        guild = self.bot.get_guild(config.GUILD_ID)
        channel = guild.get_channel(self.store.state[group + '_channel']) if guild else None
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError('Configured stream channel is unavailable')
        perms = channel.permissions_for(guild.me)
        if not all((perms.view_channel, perms.send_messages, perms.embed_links, perms.read_message_history)):
            raise RuntimeError('Stream channel permissions missing')
        return channel

    def card(self, login, stream, *, ended=False, vod=None):
        def label(field, limit):
            value = stream.get(field)
            if not isinstance(value, str):
                return ''
            plain = ' '.join(value.split())
            return discord.utils.escape_mentions(discord.utils.escape_markdown(plain, ignore_links=False))[:limit]

        display = label('user_name', 100) or login
        game = label('game_name', 256)
        title = label('title', 256)
        url = 'https://www.twitch.tv/' + login
        started = int(datetime.fromisoformat(stream['started_at'].replace('Z', '+00:00')).timestamp())
        detail = f'<t:{started}:f> 開始'
        if game and title:
            detail = f'{game}　·　{detail}'
        if ended and not vod:
            detail += '\n暫未確認同場重溫。'
        embed = discord.Embed(title=title or game or display, description=detail,
                              color=0x536b86 if ended else 0x9146ff)
        embed.set_author(name=('已收台' if ended else '直播中') + '　·　' + display)
        if not ended:
            embed.set_image(url=f'https://static-cdn.jtvnw.net/previews-ttv/live_user_{login}-640x360.jpg')
        embed.set_footer(text=stream_follows.card_footer(login, stream['id'], ended=ended))
        # Register the stable IDs once in cog_load, not one permanent view per post.
        interactive = getattr(self.store, 'follows', None) and identity(stream)
        view = stream_follows.StreamButtons(timeout=180, ended=ended) if interactive else discord.ui.View()
        view.add_item(discord.ui.Button(label='重溫 VOD' if ended and vod else '前往頻道' if ended else '觀看直播',
                                        url=vod if ended and vod else url))
        return embed, view

    async def recover_pending(self, channel, login, pending):
        after = datetime.fromtimestamp(pending['reserved_at'], timezone.utc) - timedelta(seconds=10)
        scanned = 0
        async for message in channel.history(limit=100, after=after, oldest_first=True):
            scanned += 1
            if stream_follows.matches(message, self.bot.user.id, login, pending['stream']['id']):
                return message
        if scanned >= 100:
            raise RuntimeError('Pending stream recovery history limit reached')
        return None

    async def send_live(self, login, e, stream):
        pending = e.get('pending')
        subscriptions = getattr(self.store, 'follows', None)
        recovering = bool(pending)
        if subscriptions:
            # A process can exit after recording the card but before clearing pending.
            reserved = pending['stream'] if pending else stream
            previous = subscriptions.previous(config.GUILD_ID, reserved)
            if previous:
                # A transient offline response or restart must not create another card.
                channel_id, message_id, original_login = previous
                if pending:
                    e.update(stream_id=reserved['id'], started_at=reserved['started_at'], stream=reserved,
                             message_id=message_id, message_channel=channel_id, pending=None)
                    self.store.save()
                    return
                if message_id and original_login == login:
                    channel = self.bot.get_channel(channel_id)
                    if not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID:
                        raise RuntimeError('Previous stream channel unavailable')
                    try:
                        message = await channel.fetch_message(message_id)
                        if not stream_follows.matches(message, self.bot.user.id, login, stream['id']):
                            raise RuntimeError('Previous stream card mismatch')
                        embed, view = self.card(login, stream)
                        await message.edit(content='', embed=embed, view=view, allowed_mentions=NONE)
                    except discord.NotFound:
                        message_id = channel_id = None
                else:
                    message_id = channel_id = None
                e.update(stream_id=stream['id'], started_at=stream['started_at'], stream=stream,
                         message_id=message_id, message_channel=channel_id, pending=None)
                self.store.save()
                return
        if pending:
            channel = self.bot.get_channel(pending['channel'])
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID:
                raise RuntimeError('Pending stream channel unavailable')
            message = await self.recover_pending(channel, login, pending)
            if message is None and (not stream or stream['id'] != pending['stream']['id']
                                    or identity(stream) != identity(pending['stream'])):
                # A failed/ambiguous old send must never backfill a session that's already over.
                e['pending'] = None
                self.store.save()
                return
            stream = pending['stream']
        else:
            channel = self.channel(e['group'])
            pending = {'stream': stream, 'channel': channel.id, 'reserved_at': time.time()}
            e['pending'] = pending
            self.store.save()  # Reserve before external side effects; recovery checks history after restart.
            message = None
        if message is None:
            embed, view = self.card(login, stream)
            message = await channel.send(content='', embed=embed, view=view, allowed_mentions=NONE, silent=True)
        batch = None
        if subscriptions:
            batch = subscriptions.record(config.GUILD_ID, login, stream, channel.id, message.id,
                                         notify=stream_follows.OPENING_DMS_ENABLED and not recovering)
        e.update(stream_id=stream['id'], started_at=stream['started_at'], stream=stream,
                 message_id=message.id, message_channel=channel.id, pending=None)
        self.store.save()
        self.observe('account:'+login, 'sent', delivered=True)
        return batch

    async def end_card(self, login, e):
        if e.get('message_id'):
            channel = self.bot.get_channel(e['message_channel'])
            if not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID:
                raise RuntimeError('Existing stream channel unavailable')
            vod = None
            try:
                data = await self.api.get('videos', [('user_id', e['stream']['user_id']), ('type', 'archive'), ('first', '1')])
                vod = same_session_vod(e, data)
            except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError):
                pass  # Optional VOD must not prevent closing the card.
            embed, view = self.card(login, e['stream'], ended=True, vod=vod)
            try:
                message = await channel.fetch_message(e['message_id'])
                await message.edit(content='', embed=embed, view=view, allowed_mentions=NONE)
                if getattr(self.store, 'follows', None):
                    self.store.follows.record(config.GUILD_ID, login, e['stream'], e['message_channel'], e['message_id'])
                self.observe('account:'+login, 'updated', delivered=True)
            except discord.NotFound:
                pass  # Deleted cards are never reposted.
        e.update(stream_id=None, started_at=None, message_id=None, message_channel=None, pending=None)
        self.store.save()

    @tasks.loop(seconds=30)
    async def poll(self):
        batches = []
        try:
            async with self.lock:
                if not self.store.state['enabled'] or not self.api:
                    return
                now = time.time()
                due = self.store.due(now)
                if not due:
                    return
                self.channel('member')
                self.channel('partner')
                self.observe('api', 'attempting')
                guild = self.bot.get_guild(config.GUILD_ID) if hasattr(self.bot, "get_guild") else None
                if guild:
                    due = await center.check_departures(self, guild, due)
                due, profiles = await center.check_accounts(self, due, now)
                if not due:
                    return
                streams = await self.api.streams(due)
                self.observe('api', 'obtained', obtained=True)
                failed = False
                for login in due:
                    e, stream = self.store.state['entries'][login], streams.get(login)
                    if stream and e.get('twitch_id') and stream.get('user_id') != e['twitch_id']:
                        if not stream.get('user_id'):
                            raise RuntimeError('Missing Twitch identity')
                        await center.suspend(self, [login])
                        continue
                    e.setdefault('observed_since', now)
                    # Never move an existing or reserved card. New sessions use the reconciled group.
                    refresh_observed(self.store.state, login, profiles, stream)
                    if stream:
                        e['last_live'] = now
                    action = transition(e, stream)
                    # A delivery failure also advances last_check. Do not certify the old
                    # broadcast while reconciling an ended or recovered card.
                    e.pop('verified_stream', None)
                    try:
                        if action == 'baseline':
                            # Migration/new/resumed entries do not backfill already-live sessions.
                            if e.get('message_id') and (not stream or stream['id'] != e.get('stream_id')):
                                await self.end_card(login, e)
                            e.update(initialized=True, stream_id=stream['id'] if stream else None,
                                     started_at=stream['started_at'] if stream else None)
                            if stream:
                                e['stream'] = stream
                                self.store.follows.record(config.GUILD_ID, login, stream,
                                                          e.get('message_channel'), e.get('message_id'))
                        elif action == 'pending':
                            await self.send_live(login, e, stream)
                        elif action == 'live':
                            if e.get('stream_id'):
                                await self.end_card(login, e)
                            batch = await self.send_live(login, e, stream)
                            if batch:
                                batches.append(batch)
                        elif action == 'offline':
                            await self.end_card(login, e)
                        # Keep the original public card and delivery snapshot intact.
                        # The game can change mid-session without triggering a new card.
                        e['verified_stream'] = (
                            dict(id=stream['id'], user_id=identity(stream), game_name=stream.get('game_name'))
                            if stream else None)
                        e['last_check'] = now
                        self.store.save()
                        self.observe('account:'+login, action, obtained=True, pending=bool(e.get('pending')))
                    except (discord.HTTPException, RuntimeError, aiohttp.ClientError, asyncio.TimeoutError):
                        # Each account retries on its own cadence; no hot retry loop or false offline.
                        e['last_check'] = now
                        self.store.save()
                        failed = True
                        self.observe('account:'+login, 'delivery_failed', failed=True, pending=True)
                        self.last_error = f'{login}: 通知更新失敗，會按原頻率重試。'
                        log.warning('Stream delivery deferred for %s', login)
                if not failed: self.last_error = ''
                self.observe('delivery', 'partial_failure' if failed else 'checked_current_batch', failed=failed, pending=failed, succeeded=not failed)
                self.last_success = now
                self.store.state['metrics'] = {'last_success': now, 'requests_session': self.api.requests,
                                               'roster': len(self.store.state['entries'])}
                self.store.save()
            # Never keep the roster lock during subscriber permission checks or DMs.
            for batch in batches:
                await stream_follows.deliver(self, batch)
        except Exception as exc:
            self.observe('api', 'check_failed', failed=True)
            self.last_error = f'直播檢查失敗：{type(exc).__name__}（未改為收台）'
            log.warning('Stream check failed: %s', type(exc).__name__)
            await asyncio.sleep(30)  # A failing API is never polled more frequently than once per minute.

    @poll.before_loop
    async def before_poll(self):
        await self.bot.wait_until_ready()

    def embed(self, selected=None):
        s = self.store.state
        rows = s['entries']
        member = sum(e['group'] == 'member' for e in rows.values())
        lines = [f"狀態：{'運行中' if s['enabled'] else '已暫停'}｜Twitch：{'已設定' if self.api else '未設定'}",
                 f"名單：{member} 位成員／{len(rows) - member} 位友台",
                 f"成員每 5 分鐘｜友台每 {s['partner_minutes']} 分鐘",
                 "Twitch 顯示名稱以「家用夠の」開頭屬成員台。手動切換只維持至下次成功核對名稱。",
                 "兩類直播卡均靜音。開台提醒請在 Twitch 開啟。",
                 f"成員：<#{s['member_channel']}>｜友台：<#{s['partner_channel']}>",
                 '每場一張卡；收台更新原卡，刪除咗嘅卡唔補發。',
                 '新增／恢復／切換首次檢查只建立基準，唔補發已開台直播。']
        inactive = sum(center.inactive(e) for e in rows.values())
        invalid = sum(bool(e.get('identity_issue')) for e in rows.values())
        lines.append(f'待審 {len(center.pending(s))} 份 · 60 天未觀察到直播 {inactive} 個 · 帳號異常 {invalid} 個')
        lines.append(f'友台待核對 {len(center.partner_issues(s))} 個')
        if selected in rows:
            e = rows[selected]
            lines.append(f"\n已選：**{selected}**｜{'成員' if e['group'] == 'member' else '友台'}｜{'啟用' if e['enabled'] else '停用'}")
            lines.append('配對 Discord ID · ' + str(e.get('owner_id') or '未配對'))
            if center.inactive(e):
                lines.append('最近 60 天未觀察到直播，請核對是否仍在使用。')
            if e.get('identity_issue'):
                lines.append('頻道無法核實，已暫停。請核對 Twitch 帳號歸屬。')
        rows, bad = safe_snapshot(self.store)
        api_success = rows.get('api', {}).get('obtained')
        lines.append('最後成功 API 查詢：' + (f'<t:{int(api_success)}:R>' if api_success else '未知'))
        lines.append('交付狀態：' + rows.get('delivery', {}).get('result', '未知'))
        if self.last_error:
            lines.append('最近錯誤：' + self.last_error)
        lines.append(f"本次程序 Twitch 請求：{self.api.requests if self.api else 0}")
        return discord.Embed(title='📺 直播名單管理', description='\n'.join(lines), color=0x9146ff)

    async def show(self, inter, selected=None, page=0):
        if not await authorized(inter):
            return
        kwargs = dict(embed=self.embed(selected), view=StreamAdmin(self, selected, page), allowed_mentions=NONE)
        if inter.response.is_done():
            if inter.response.type == discord.InteractionResponseType.deferred_message_update:
                await inter.edit_original_response(**kwargs)
            else:
                await inter.followup.send(**kwargs, ephemeral=True)
        elif inter.type == discord.InteractionType.component:
            await inter.response.edit_message(**kwargs)
        else:
            await inter.response.send_message(**kwargs, ephemeral=True)

    async def menu_entry(self, inter):
        if not await authorized(inter):
            return
        await inter.response.send_message(embed=self.embed(), view=StreamAdmin(self), ephemeral=True, allowed_mentions=NONE)

    @app_commands.command(name='stream_demo', description='在「驗收手記」示範直播訂閱、取消訂閱及原卡收台')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    async def demo(self, inter: discord.Interaction):
        if not await authorized(inter):
            return
        if inter.channel_id != STREAM_SANDBOX_CHANNEL:
            return await inter.response.send_message(f'請在 <#{STREAM_SANDBOX_CHANNEL}> 執行；示範只會發到沙盤。', ephemeral=True)
        await inter.response.defer(ephemeral=True)
        session = StreamDemoSession(self.bot, inter.channel, inter.id)
        async with session.lock:
            await session.check()
        view = StreamDemoView(session)
        message = await inter.channel.send(session.summary(), view=view, allowed_mentions=NONE, silent=True)
        await inter.followup.send(f'沙盤示範已建立：{message.jump_url}', ephemeral=True)

    @app_commands.command(name='stream_admin', description='管理直播名單、檢查頻率及通知狀態')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    async def admin(self, inter: discord.Interaction):
        await self.menu_entry(inter)

    @app_commands.command(name='stream_channels', description='管理員：設定成員及友台直播通知頻道')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    async def channels(self, inter: discord.Interaction, member: discord.TextChannel, partner: discord.TextChannel):
        if not await authorized(inter):
            return
        if any(c.guild.id != config.GUILD_ID for c in (member, partner)):
            return await inter.response.send_message('只可用本伺服器頻道。', ephemeral=True)
        for channel in (member, partner):
            perms = channel.permissions_for(inter.guild.me)
            if not all((perms.view_channel, perms.send_messages, perms.embed_links, perms.read_message_history)):
                return await inter.response.send_message('Bot 需要查看、發送、嵌入連結及讀取歷史權限。', ephemeral=True)
        await inter.response.defer(ephemeral=True)
        async with self.lock:
            self.store.state.update(member_channel=member.id, partner_channel=partner.id)
            self.store.save()
        await self.show(inter)

    @app_commands.command(name='stream_panel', description='管理員：建立固定直播管理按鈕')
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    @app_commands.default_permissions(manage_guild=True)
    async def panel(self, inter: discord.Interaction, channel: discord.TextChannel):
        if not await authorized(inter):
            return
        if channel.guild.id != config.GUILD_ID or channel.permissions_for(inter.guild.default_role).view_channel:
            return await inter.response.send_message('請選擇管理員專用頻道。', ephemeral=True)
        await inter.response.defer(ephemeral=True)
        message = await channel.send('📺 **直播通知管理**\n成員 5 分鐘／友台 30 分鐘起；每場一張卡，收台更新原卡。\n按鈕只限管理員；名單及設定只會向操作者顯示。',
                                     view=StreamPanel(), allowed_mentions=NONE)
        await inter.followup.send(message.jump_url, ephemeral=True)


STREAM_SANDBOX_CHANNEL = 1564479766013149286
DEMO_SECONDS = 20 * 60


class DemoApplication(SafeModal, title="直播宣傳申請・沙盤 (Beta)"):
    """Reuse only the field definitions, never the production submission flow."""
    login = center.Application.login
    games = center.Application.games
    language = center.Application.language
    bio = center.Application.bio

    def __init__(self, uid):
        super().__init__(timeout=300)
        self.uid = uid

    async def on_submit(self, i):
        if i.user.id != self.uid or i.guild_id != config.GUILD_ID or i.channel_id != STREAM_SANDBOX_CHANNEL:
            return await center.private(i, "此測試表格已失效。")
        await center.private(i, "🧪 模擬完成，未儲存資料、提交申請、派發角色或通知任何人。")


DEMO_DIRECT_SECONDS = 1.25
DEMO_LOOKUP_SECONDS = 10
DEMO_INVALID = '無法核對這張測試卡，請使用有效的沙盤直播卡。'
DEMO_RETRY = 'Discord 核對暫時未完成，請稍後再按原卡的「自薦開台」。'


async def demo_failure(i, reason, error=None):
    # Fixed categories only. Never log interaction payloads, accounts or form data.
    cause = error.__cause__ if isinstance(error, SourceUnavailable) else error
    if isinstance(cause, TimeoutError):
        reason = 'timeout'
    elif isinstance(cause, discord.HTTPException):
        reason = 'unavailable' if cause.status in (403, 404) else 'http'
    elif isinstance(cause, (aiohttp.ClientError, OSError)):
        reason = 'network'
    log.warning('Demo application check failed: %s', reason)
    retry = reason in ('timeout', 'http', 'network')
    await center.private(i, DEMO_RETRY if retry else DEMO_INVALID)


class DemoContinue(SafeView):
    """A deferred response cannot open a modal. Require a new, private interaction."""

    def __init__(self, card, member, channel, mid):
        super().__init__(timeout=60)
        self.card, self.channel, self.mid = card, channel, mid
        self.owner, self.joined = member.id, member.joined_at
        self.expires = time.monotonic() + 60

    @discord.ui.button(label='繼續填寫測試表格', style=discord.ButtonStyle.primary)
    async def resume(self, i, button):
        # Discord supplies current effective channel permissions on this second click.
        if (i.guild_id != config.GUILD_ID or i.channel_id != STREAM_SANDBOX_CHANNEL
                or i.user.bot or i.user.id != self.owner or i.user.joined_at != self.joined
                or not i.message or not i.message.flags.ephemeral
                or i.message.author.id != i.client.user.id
                or not i.permissions.view_channel or not i.permissions.read_message_history
                or time.monotonic() >= self.expires):
            return await demo_failure(i, 'continuation')
        try:
            async with asyncio.timeout(2):
                message = await self.channel.fetch_message(self.mid)
                async with self.card.session.lock:
                    valid = self.card.valid(i, message) and time.monotonic() < self.expires
        except (discord.HTTPException, aiohttp.ClientError, OSError) as exc:
            return await demo_failure(i, 'refresh', exc)
        if not valid:
            return await demo_failure(i, 'changed')
        await i.response.send_modal(DemoApplication(self.owner))


class DemoFollowButtons(stream_follows.FollowButtons):
    """These controls cannot dispatch to the permanent stream:follow:* handlers."""

    def __init__(self, session, login, *, ended=False):
        super().__init__(timeout=DEMO_SECONDS)
        self.ended = ended
        # end_card clears the live entry after editing this exact message.
        self.closed_mid = session.store.state['entries'][login]['message_id'] if ended else None
        self.session, self.login = session, login
        self.stream_id = session.streams[login]['id']
        prefix = f'stream:demo:{self.stream_id}'
        self.subscribe.custom_id = prefix + ':on'
        self.cancel.custom_id = prefix + ':off'
        self.status.custom_id = prefix + ':status'
        self.apply.custom_id = prefix + (':ended:apply' if ended else ':live:apply')
        if ended:
            self.apply.style = center.BRAND
            for item in (self.subscribe, self.cancel, self.status):
                self.remove_item(item)

    @discord.ui.button(label='我的測試訂閱')
    async def status(self, i, button):
        await self.toggle(i, subscribe=None)

    @discord.ui.button(label='自薦開台', emoji='📺')
    async def apply(self, i, button):
        if not self.valid(i, i.message):
            return await demo_failure(i, 'source')
        source = Source(i.user.id, config.GUILD_ID, STREAM_SANDBOX_CHANNEL, i.message.id)

        async def check():
            async with asyncio.timeout(DEMO_LOOKUP_SECONDS):
                member, channel, message = await source.resolve(i)
                async with self.session.lock:
                    if (not self.valid(i, message) or channel.id != STREAM_SANDBOX_CHANNEL
                            or member.id != i.user.id or not member.joined_at
                            or member.joined_at != i.user.joined_at):
                        return None
                    return member, channel

        # Keep one lookup alive across the private acknowledgement. Only a fast
        # check can use the initial interaction response to open a modal directly.
        task = asyncio.create_task(check())
        try:
            done, _ = await asyncio.wait({task}, timeout=DEMO_DIRECT_SECONDS)
            if not done:
                await i.response.defer(ephemeral=True, thinking=True)
            try:
                result = await task
            except (SourceUnavailable, discord.HTTPException, aiohttp.ClientError, OSError) as exc:
                return await demo_failure(i, 'access', exc)
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if not result or not self.valid(i, i.message):
            return await demo_failure(i, 'changed')
        if done:
            return await i.response.send_modal(DemoApplication(i.user.id))
        member, channel = result
        await center.private(i, '🧪 已核對測試卡。請在 60 秒內繼續，逾時請再按原卡。',
                             view=DemoContinue(self, member, channel, i.message.id))

    def valid(self, i, message):
        entry = self.session.store.state['entries'][self.login]
        return (self.ended == self.session.ended and time.monotonic() < self.session.expires
                and i.guild_id == config.GUILD_ID and i.channel_id == STREAM_SANDBOX_CHANNEL
                and (self.ended or (entry['message_channel'] == STREAM_SANDBOX_CHANNEL
                                    and entry['stream_id'] == self.stream_id))
                and message is not None and message.id == (self.closed_mid if self.ended else entry['message_id'])
                and message.author.id == self.session.bot.user.id
                and any(e.footer.text == stream_follows.card_footer(self.login, self.stream_id, ended=self.ended, demo=True)
                        for e in message.embeds))

    async def toggle(self, i, *, subscribe):
        await i.response.defer(ephemeral=True, thinking=True)
        expired = DEMO_INVALID
        if self.ended or not self.valid(i, i.message):
            return await center.private(i, expired)
        uid = i.user.id
        try:
            source = Source(uid, config.GUILD_ID, STREAM_SANDBOX_CHANNEL, i.message.id)
            member, channel, message = await source.resolve(i)
        except (SourceUnavailable, discord.HTTPException, aiohttp.ClientError, OSError):
            return await center.private(i, expired)
        async with self.session.lock:
            # The host may have ended the demo during the permission lookup.
            if (not self.valid(i, message) or channel.id != STREAM_SANDBOX_CHANNEL
                    or member.id != uid or not member.joined_at or member.joined_at != i.user.joined_at):
                result = expired
            else:
                viewers = self.session.subscriptions[self.login]
                following = viewers.get(uid) == member.joined_at
                if subscribe is True:
                    viewers[uid] = member.joined_at
                    action = '已經訂閱' if following else '已訂閱'
                elif subscribe is False:
                    viewers.pop(uid, None)
                    action = '已取消訂閱' if following else '尚未訂閱'
                else:
                    action = '已訂閱' if following else '尚未訂閱'
                name = self.session.streams[self.login]['user_name']
                result = f'🧪 你{action}「{name}」。只限本次沙盤，不會發送私訊或更改正式訂閱。'
        await center.private(i, result)

    async def on_timeout(self):
        self.session.subscriptions[self.login].clear()


class DemoStore:
    def __init__(self):
        self.state = default_state()
        self.state['member_ping'] = False

    def save(self):
        pass  # Deliberately isolated in memory; never touches the production database.


class DemoAPI:
    async def get(self, *args, **kwargs):
        return {'data': []}  # No Twitch network calls, including optional VOD lookups.


class StreamDemoSession(StreamAlerts):
    """Exercises real send_live/end_card paths with a fixed sandbox-only route."""
    def __init__(self, bot, channel, session_id):
        if channel.id != STREAM_SANDBOX_CHANNEL or channel.guild.id != config.GUILD_ID:
            raise ValueError('Stream demo is restricted to the sandbox')
        self.bot, self.sandbox, self.lock = bot, channel, asyncio.Lock()
        self.store, self.api = DemoStore(), DemoAPI()
        self.ended, self.checks = False, 0
        self.expires = time.monotonic() + DEMO_SECONDS
        self.sent_ids = []
        started = datetime.now(timezone.utc).isoformat()
        self.streams = {}
        for login, group, display in [('jeff_con9sole', 'member', '成員台（模擬）'),
                                      ('fatboychiu', 'partner', '友台（模擬）')]:
            self.store.state['entries'][login] = {
                'group': group, 'enabled': True, 'initialized': True, 'last_check': 0,
                'stream_id': None, 'started_at': None, 'message_id': None,
                'message_channel': None, 'pending': None}
            self.streams[login] = {'id': f'demo-{session_id}-{login}', 'user_login': login,
                'user_name': display, 'user_id': 'demo', 'started_at': started,
                'title': '【沙盤模擬】一齊打機，測試直播通知', 'game_name': '測試遊戲（模擬資料）'}
        self.subscriptions = {login: {} for login in self.streams}

    def channel(self, group):
        return self.sandbox

    def card(self, login, stream, *, ended=False, vod=None):
        embed, view = super().card(login, stream, ended=ended, vod=vod)
        embed.set_footer(text=stream_follows.card_footer(login, stream["id"], ended=ended, demo=True))
        embed.title = ('【沙盤模擬・成員】' if self.store.state['entries'][login]['group'] == 'member'
                       else '【沙盤模擬・友台】') + '開台通知示範 (Beta)' + (' · 已收台' if ended else '')
        controls = DemoFollowButtons(self, login, ended=ended)
        for item in list(view.children):
            if isinstance(item, discord.ui.Button) and item.url:
                view.remove_item(item)
                controls.add_item(item)
        view = controls
        note = '測試訂閱已清除。' if ended else '訂閱只限本次測試，不會發送私訊。'
        embed.description = f'🧪 **模擬資料，{note}**\n' + embed.description
        embed.set_image(url=None)
        embed.add_field(name='檢查頻率', value='每 5 分鐘' if self.store.state['entries'][login]['group'] == 'member' else '每 30 分鐘', inline=True)
        return embed, view

    async def check(self, *, close=False):
        if close:
            self.ended = True
            for viewers in self.subscriptions.values():
                viewers.clear()
        actions = []
        for login, e in self.store.state['entries'].items():
            stream = None if self.ended else self.streams[login]
            action = transition(e, stream)
            if action == 'live':
                await self.send_live(login, e, stream)
                self.sent_ids.append(e['message_id'])
            elif action == 'offline':
                await self.end_card(login, e)
            actions.append(action)
        self.checks += 1
        return actions

    def summary(self):
        links = '｜'.join(f'[第 {i} 張卡](https://discord.com/channels/{config.GUILD_ID}/{self.sandbox.id}/{mid})'
                         for i, mid in enumerate(self.sent_ids, 1))
        guidance = ('本次測試訂閱已清除。' if self.ended else
                    '可在兩張卡分別訂閱、取消或查看自己的測試訂閱。只顯示私人結果，不會發送通知。')
        return ('🧪 **直播通知沙盤示範 (Beta)**\n'
                f"狀態：{'已收台（原卡已更新）' if self.ended else '模擬直播中'}｜直播卡 {len(self.sent_ids)} 張｜檢查 {self.checks} 輪\n"
                f'{guidance}\n'
                '「重複檢查」應保持原有卡數；「模擬收台」會改原卡，唔另發收台通知。\n'
                '正式名單／狀態不變；Twitch API 呼叫 0。按鈕有效 20 分鐘。\n' + links)


class StreamDemoView(AdminView):
    def __init__(self, session):
        super().__init__(timeout=DEMO_SECONDS)
        self.session = session

    @discord.ui.button(label='重複檢查（唔新增卡）', style=discord.ButtonStyle.secondary)
    async def repeat(self, inter, button):
        await inter.response.defer()
        async with self.session.lock:
            await self.session.check()
            await inter.edit_original_response(content=self.session.summary(), view=self, allowed_mentions=NONE)

    @discord.ui.button(label='模擬收台（更新原卡）', style=discord.ButtonStyle.primary)
    async def close(self, inter, button):
        await inter.response.defer()
        async with self.session.lock:
            await self.session.check(close=True)
            button.disabled = True
            await inter.edit_original_response(content=self.session.summary(), view=self, allowed_mentions=NONE)


async def setup(bot):
    await bot.add_cog(StreamAlerts(bot))
