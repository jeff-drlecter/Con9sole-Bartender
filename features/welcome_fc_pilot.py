"""Time-boxed Welcome discovery; private links, no implicit signup or reminders."""
import math
import time
from types import SimpleNamespace

import discord
import config
from core.ui import SafeView
from features.plan_browse_ui import clipped, tonight_pick, words
from features.plan_services import AccessError, fresh_source, query
from features.squad_plans import tonight_end

DURATION = 14 * 86400
BUTTON_ID = 'entry:fc-tonight:v1'
FC_GAME = 'EA SPORTS FC'
NONE = discord.AllowedMentions.none()
FAILURES = (AccessError, discord.HTTPException, OSError, TimeoutError, ValueError)


def pilot_active(now=None):
    # Explicit deployment configuration: process restarts never reset the window.
    start = getattr(config, 'FC_WELCOME_PILOT_START', 0)
    now = time.time() if now is None else now
    return (type(start) in (int, float) and math.isfinite(start) and start > 0
            and start <= now < start + DURATION)


def fc_channel(cog, guild):
    from features.squad_chat_prompt import configured_game
    channels = [c for c in guild.text_channels
                if c.id == getattr(config, 'FC_WELCOME_PILOT_CHANNEL_ID', 0)
                and configured_game(cog, c) == FC_GAME]
    if len(channels) != 1:
        raise AccessError('route_unavailable')
    return channels[0]


async def authorize(cog, i, channel_id=None):
    from cogs.squad_plans import allowed
    from features.squad_chat_prompt import configured_game
    if (not pilot_active() or i.guild_id != config.GUILD_ID or i.guild is None
            or i.channel_id != config.WELCOME_CHANNEL_ID):
        raise AccessError('pilot_unavailable')
    await fresh_source(i.guild, i.user.id, i.channel_id)
    channel = fc_channel(cog, i.guild)
    if channel_id is not None and channel.id != channel_id:
        raise AccessError('route_changed')
    member, channel = await fresh_source(i.guild, i.user.id, channel.id)
    if (not pilot_active() or fc_channel(cog, i.guild).id != channel.id
            or configured_game(cog, channel) != FC_GAME
            or not allowed(SimpleNamespace(guild_id=i.guild_id, user=member, channel=channel))):
        raise AccessError('denied')
    return member, channel, FC_GAME


async def query_plans(cog, i, channel):
    return await query(cog, i.guild, i.user.id, game=FC_GAME, channel_id=channel.id)


def current_plans(cog, checked, guild, channel, actor):
    """Exact canonical game and source after all awaits, not channel/name inference."""
    now = cog.book.clock()
    rows = []
    for row in checked:
        plan = cog.book.get(row['id'])
        if (plan and plan['guild'] == guild and plan['channel'] == channel
                and plan['game'] == FC_GAME and row['game'] == FC_GAME
                and row['url'] == f"https://discord.com/channels/{guild}/{channel}/{plan['message']}"
                and tonight_pick(cog, row, actor, now, tonight_end(now))):
            rows.append(row)
    return rows


def current_interests(cog, checked, guild, channel):
    rows = []
    for key, message in checked:
        row = cog.book.interest(key)
        if (row and row['guild'] == guild and row['channel'] == channel
                and row['game'] == FC_GAME and row['message'] == message
                and row['status'] == 'open' and cog.book.clock() < row['expires']):
            rows.append(row)
    return rows


async def query_interests(cog, i, channel):
    from features.plan_services import source
    checked = []
    for row in cog.book.interests(statuses={'open'}):
        if not current_interests(cog, [(row['id'], row['message'])], i.guild_id, channel.id):
            continue
        try:
            await source(cog, i.guild, i.user.id, row)
        except AccessError as exc:
            if exc.reason == 'temporary_failure':
                raise
            continue
        checked.append((row['id'], row['message']))
    return checked


async def unavailable(i):
    await i.edit_original_response(content=words(i,
        'FC 試行已結束或暫時無法核對入口及權限。請從主選單開啟約局；未替你報名或開啟通知。',
        'FC 試行已完結，或者暫時核對唔到入口同權限。請由主選單開約局；未幫你報名或開通知。'),
        embed=None, view=None, allowed_mentions=NONE)


async def open_tonight(i, *, current=None):
    # Component updates edit their source. Only reuse a page Discord marks private.
    private_page = current is not None and getattr(getattr(getattr(i, "message", None), "flags", None), "ephemeral", False)
    await i.response.defer(ephemeral=True, thinking=not private_page)
    cog = i.client.get_cog('SquadPlans')
    if cog is None:
        await unavailable(i)
        return
    try:
        if current is not None:
            current.check(i)
        _, channel, _ = await authorize(cog, i, current.channel if current else None)
        rows = await query_plans(cog, i, channel)
        checked_interests = await query_interests(cog, i, channel)
        from features.squad_card_fc import query_rooms, current_rooms
        cards = i.client.get_cog('SquadCards')
        checked_rooms = await query_rooms(cards, i, channel)
        await authorize(cog, i, channel.id)
        if current is not None:
            current.check(i)
        now = cog.book.clock()
        interests = current_interests(cog, checked_interests, i.guild_id, channel.id)
        rows = current_plans(cog, rows, i.guild_id, channel.id, i.user.id)
        rooms = current_rooms(cards, checked_rooms, channel.id)
    except FAILURES:
        await unavailable(i)
        return
    embed = discord.Embed(title=words(i, '🎮 FC 今晚玩什麼？', '🎮 FC 今晚有咩玩？'), colour=0x4087DE)
    for room in rooms[:5]:
        embed.add_field(name=f"🟢 即時球會招募 · {room['mode']}", inline=False,
            value=room['detail'] + f"\n[查看原招募卡，自行決定是否加入]({room['url']})")
    for row in rows[:10]:
        places = '招募人數不限' if row['remaining'] is None else f"尚有 {row['remaining']} 個名額"
        embed.add_field(name=clipped(row['game'], 80), inline=False,
            value=f"<t:{int(row['start'])}:f> · {places}\n{clipped(row['mode'], 100)}\n[查看原卡及報名]({row['url']})")
    for row in interests[:10]:
        url = f"https://discord.com/channels/{i.guild_id}/{channel.id}/{row['message']}"
        embed.add_field(name='🌙 FC · 今晚先揪人', inline=False,
            value=f"有興趣 {1 + len(row['members'])} 人（包括發起人） · 時間待定\n"
                  f"<t:{int(row['expires'])}:f> 截止 · 表態不等於報名\n[查看原意向卡]({url})")
    embed.description = (words(i,
        f'找到 {len(rows)} 個今晚可加入的 FC 約局、{len(interests)} 張仍在揪人的意向卡，各顯示前 10 項。',
        f'搵到 {len(rows)} 個今晚仲有位嘅 FC 約局、{len(interests)} 張仲揪緊人嘅意向卡，各顯示頭 10 項。')
        if rows or interests or rooms else words(i,
        '目前沒有核對到今晚可加入的 FC 約局或意向卡。可選「先揪人，時間再夾」：在 FC 組隊頻道建立靜默意向卡，其他人可自行表態並撤回；不等於報名。',
        '暫時未搵到今晚仲有位嘅 FC 局或意向卡。可揀「先揪人，時間再夾」：喺 FC 組隊頻道開靜默意向卡，其他人可自己表態同撤回；唔等於報名。'))
    if rooms:
        embed.description += words(i,
            f'\n另有 {len(rooms)} 個可中途加入的球會房，顯示前 5 項；空位以原卡及房間為準。',
            f'\n另有 {len(rooms)} 個可以中途加入嘅球會房，顯示頭 5 項；空位以原卡同房間為準。')
    embed.set_footer(text=words(i, '截至下個香港／台灣時間 04:00 · 名額以原卡為準 · 未報名或開啟通知',
        '截至下個香港／台灣時間 04:00 · 名額以原卡為準 · 未報名或開通知'))
    # A Welcome reopen keeps one receipt per member/channel/night across restarts.
    view = WelcomeTonightView(cog, i.user.id, channel.id,
        prompt_id=current.prompt_id if current else int(tonight_end(now)),
        expires=current.expires if current else min(time.time() + 600, tonight_end(now)), empty=not rows and not interests and not rooms)
    view.refresh.label = words(i, '重新查看今晚約局', '再睇今晚有咩局')
    await i.edit_original_response(content=None, embed=embed, view=view, allowed_mentions=NONE)


class WelcomeTonightView(SafeView):
    def __init__(self, cog, owner, channel, *, prompt_id, expires, empty):
        super().__init__(timeout=600)
        self.cog, self.owner, self.channel = cog, owner, channel
        self.prompt_id, self.expires = prompt_id, expires
        if not empty:
            self.remove_item(self.gather)

    def check(self, i):
        if (i.user.id != self.owner or self.is_finished() or time.time() >= self.expires
                or self.prompt_id != int(tonight_end(self.cog.book.clock()))):
            raise AccessError('expired')

    @discord.ui.button(label='重新查看今晚約局')
    async def refresh(self, i, button):
        await open_tonight(i, current=self)

    @discord.ui.button(label='先揪人，時間再夾', style=discord.ButtonStyle.primary)
    async def gather(self, i, button):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            self.check(i)
            _, channel, _ = await authorize(self.cog, i, self.channel)
            self.check(i)
        except FAILURES:
            await unavailable(i)
            return
        from features.squad_interest_card import open_interest
        await open_interest(self.cog, i, channel, prompt_id=self.prompt_id,
            expires=self.expires, welcome=True)


class WelcomeTonightEntry(SafeView):
    """Keep the old public ID. The pilot cutoff still governs legacy private actions."""
    def __init__(self):
        super().__init__(timeout=None)
        from features.welcome_board import enter
        button = discord.ui.Button(label='今晚玩什麼？', emoji='🎮', custom_id=BUTTON_ID, row=2)
        button.callback = enter
        self.add_item(button)
