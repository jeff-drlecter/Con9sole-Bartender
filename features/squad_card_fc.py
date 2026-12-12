"""FC pilot room intent and read-only discovery; no signup or notification."""
from copy import copy

import discord
import config
from core import squad_modes
from core.ui import SafeView
from features.plan_services import AccessError, source
from features.plan_browse_ui import words
from features.squad_plans import PLAY_STYLES

NONE = discord.AllowedMentions.none()
CLUBS = {'Clubs 球會', 'Clubs Rush'}


def enabled(channel, session):
    from features.welcome_fc_pilot import pilot_active
    return (pilot_active() and channel is not None
            and squad_modes.voice_profile(channel, session) == 'fc'
            and session.get('destination') == getattr(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 0)
            and not session.get('plan_id') and not session.get('voice_invite', {}).get('plan')
            and session.get('ended') is None)


def details(channel, session):
    """Room capacity and requested teammates are distinct, not game team size."""
    count = sum(not member.bot for member in channel.members)
    limit = channel.user_limit
    places = max(0, limit - len(channel.members)) if limit else None
    capacity = f'{count}/{limit} 人' if limit else f'{count} 人（房間不限人數）'
    vacancy = f'房間空位 {places}' if places is not None else '房間空位不限'
    missing = session.get('missing')
    wanted = f'招募尚缺 {missing} 人' if missing is not None else '招募人數不限'
    drop_in = {True: '可中途加入', False: '暫不接受中途加入'}.get(session.get('fc_drop_in'), '中途加入：請先詢問房主')
    style = PLAY_STYLES.get(session.get('play_style'), '遊玩風格未設定')
    return f'{style} · {drop_in}\n目前 {capacity} · {vacancy}\n{wanted}'


def joinable(channel, session):
    return (enabled(channel, session) and session.get('mode') in CLUBS
            and session.get('fc_drop_in') is True and session.get('missing') != 0
            and session.get('message') and not session.get('missing_card')
            and any(not member.bot for member in channel.members)
            and (not channel.user_limit or len(channel.members) < channel.user_limit))


class RoomIntent(SafeView):
    def __init__(self, cog, key, session, owner):
        super().__init__(timeout=180)
        self.cog, self.key, self.session, self.owner = cog, key, session, owner
        self.source = (session.get('id'), session.get('destination'), session.get('message'),
                       session.get('community_key'), session.get('community_revision', 0))
        for value, label in {**PLAY_STYLES, '': '清除風格'}.items():
            self.choice(label, 'play_style', value, 0)
        for value, label in ((True, '可中途加入'), (False, '暫不接受加入'), (None, '先詢問房主')):
            self.choice(label, 'fc_drop_in', value, 1)

    def choice(self, label, field, value, row):
        button = discord.ui.Button(label=label, row=row)
        async def choose(i):
            await self.update(i, field, value)
        button.callback = choose
        self.add_item(button)

    async def authorize(self, i):
        if i.user.id != self.owner or self.is_finished():
            return None
        context = await self.cog.community_room(i, self.key, self.session, self.source)
        if (context and context[2] == self.owner and enabled(context[1], self.session)
                and self.owner in {m.id for m in context[1].members if not m.bot}):
            return context[1]
        return None

    async def update(self, i, field, value):
        await i.response.defer(ephemeral=True, thinking=True)
        async with self.cog.lock:
            channel = await self.authorize(i)
            if channel is None:
                await i.edit_original_response(content=words(i,
                    '只有仍在房內的房主可修改；房間、權限或試行可能已變更。',
                    '只有仲喺房入面嘅房主可以改；房間、權限或者試行可能已經變咗。'),
                    view=None, allowed_mentions=NONE)
                return
            self.session[field] = value
            self.session['dirty'] = True
            self.cog.save()
            try:
                updated = await self.cog.render(channel, self.session, manual_refresh=True, existing_only=True)
            except (discord.HTTPException, OSError, TimeoutError):
                updated = False
        content = words(i, '招募偏好已儲存，沒有發送通知。', '招募偏好已儲存，冇發通知。')
        if not updated:
            content += '\n卡片暫時未更新，請稍後重新開啟招募設定。'
        await i.edit_original_response(content=content, allowed_mentions=NONE)


async def open_intent(cog, key, session, i):
    await i.response.defer(ephemeral=True, thinking=True)
    view = RoomIntent(cog, key, session, i.user.id)
    async with cog.lock:
        channel = await view.authorize(i)
        if channel is None:
            view.stop()
            await i.edit_original_response(content=words(i,
                '只有仍在房內的房主可設定這張 FC 招募卡。', '只有仲喺房入面嘅房主可以設定呢張 FC 招募卡。'),
                allowed_mentions=NONE)
            return
    await i.edit_original_response(content=words(i,
        '選擇遊玩風格及是否接受中途加入。設定會顯示在原招募卡；不會發送通知。',
        '揀遊玩風格同接唔接受中途加入。設定會顯示喺原招募卡；唔會發通知。'),
        view=view, allowed_mentions=NONE)


def room_sources(cog, destination):
    if cog is None:
        return set()
    return {(key, row.get('id'), row.get('message'))
            for key, row in cog.state['sessions'].items()
            if row.get('destination') == destination and joinable(cog.bot.get_channel(int(key)), row)}


async def query_rooms(cog, i, destination):
    """Reauthorize original card and voice access; never list member identities."""
    if cog is None:
        return []
    checked = []
    for key, session in list(cog.state['sessions'].items()):
        cached = cog.bot.get_channel(int(key))
        if session.get('destination') != destination.id or not joinable(cached, session):
            continue
        message = session['message']
        try:
            member, _ = await source(cog, i.guild, i.user.id,
                dict(guild=i.guild_id, channel=destination.id, message=message))
            voice = copy(await i.guild.fetch_channel(int(key)))
            if not isinstance(voice, discord.VoiceChannel) or voice.guild.id != i.guild_id:
                continue
            voice.guild = member.guild  # fresh roles from source authorization
            permissions = voice.permissions_for(member)
            if not permissions.view_channel or not permissions.connect:
                continue
        except AccessError as exc:
            if exc.reason == 'temporary_failure':
                raise
            continue
        except (discord.NotFound, discord.Forbidden):
            continue
        checked.append((key, session, message, voice, member))
    return checked


def current_rooms(cog, checked, destination):
    rows = []
    for key, expected, message, voice, member in checked:
        session = cog.state['sessions'].get(key)
        current = cog.bot.get_channel(int(key))
        if (session is expected and session.get('destination') == destination
                and session.get('message') == message and joinable(current, session)
                and joinable(voice, session)
                and current.permissions_for(member).view_channel
                and current.permissions_for(member).connect):
            rows.append(dict(mode=session['mode'], detail=details(current, session),
                url=f'https://discord.com/channels/{config.GUILD_ID}/{destination}/{message}'))
    return rows
