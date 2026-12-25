"""Private, read-only suggestions. Consent and signup stay in their original flows."""
import asyncio
from copy import copy
from types import SimpleNamespace
from typing import NamedTuple

import discord

import config
from core import squad_modes
from core.private_source import Source
from core.ui import SafeView
from features import club_live_affinity, plan_services as plans
from features.card_art import banner_file
from features.club_live_preferences import ALL_GAMES, priorities
from features.club_live_status import PRIORITY, RoomStatus, room_field, room_status
from features.game_discovery import compare_game
from features.game_routing import route_table, voice_destination
from features.squad_game_chat import reserved_channel
from features.language_preferences import language
from features.menu_actions import is_private_component
from features.first_72h import FIRST_GAME_LABEL, GUIDE_ENTRY, picker_hint
from features.plan_rescue import RESCUE_LABEL, rescue_reason
from features.plan_browse_ui import browse, clipped, order_tonight, tonight_pick, words
from features.squad_plans import PLAY_STYLES, context_line, public_status, tonight_end
from features.tonight_matching_ui import open_matching

PLAN_CHECKS = 5
ROOM_CHECKS = 3
BOARD_TIMEOUT = 20
# Keep callbacks available beyond the snapshot lifetime so a late click can
# refresh the private message. Never edit it in the background after navigation.
PRIVATE_VIEW_TIMEOUT = 15 * 60
SNAPSHOT_LIFETIME = 3 * 60
NONE = discord.AllowedMentions.none()
FAILURES = (plans.AccessError, discord.HTTPException, discord.RateLimited, OSError, ValueError)


async def check_plans(cog, i, beginner, ranks):
    now = cog.book.clock()
    end = tonight_end(now)
    snapshot = cog.book.all()
    candidates = [p for p in snapshot if p['guild'] == i.guild_id
                  and (not beginner or p.get('play_style') == 'beginner')
                  and plans.tonight_candidate(p, i.user.id, now, end)]
    candidates.sort(key=lambda p: (ranks.rank(p['channel']), p['start'], p['id']))
    # Bound the deep-copy snapshot supplied to query, never swap the shared book.
    # Its get() and clock() still see edits, cancellations and the 04:00 cutoff.
    book = SimpleNamespace(all=lambda: candidates[:PLAN_CHECKS], get=cog.book.get, clock=cog.book.clock)
    rows = await plans.query(SimpleNamespace(book=book, bot=cog.bot), i.guild, i.user.id,
                             tonight=True, beginner=beginner)
    # Reading an original card alone does not grant the right to join it.
    writable = {}
    for channel_id in dict.fromkeys(r['channel'] for r in rows):
        try:
            member, channel = await plans.fresh_source(i.guild, i.user.id, channel_id)
        except plans.AccessError as exc:
            if exc.reason == 'temporary_failure':
                raise
            continue
        if channel.permissions_for(member).send_messages:
            writable[channel_id] = channel
    checked = [(r, writable[r['channel']]) for r in rows if r['channel'] in writable]
    # One extra source check at most. Never mix host guidance into beginner results.
    own = None
    if not beginner:
        own = min((p for p in snapshot if p['guild'] == i.guild_id and p['channel'] == i.channel_id
                   and p['start'] < end and rescue_reason(p, i.user.id, now)),
                  key=lambda p: p['start'], default=None)
        if own:
            try:
                await plans.source(cog, i.guild, i.user.id, own)
            except FAILURES:
                own = None
    return checked, own


def host_tip(cog, i, channel, member, own, rows):
    if not own or not channel.permissions_for(member).send_messages:
        return None
    p = cog.book.get(own['id'])
    if p != own:
        return None
    reason = rescue_reason(p, member.id, cog.book.clock())
    if not reason:
        return None
    text = (words(i, '只差 1 人', '仲欠 1 人') if reason == 'one_left' else
            words(i, '開卡至少 15 分鐘，尚無人按卡報名', '開咗卡至少 15 分鐘，仲未有人按卡報名'))
    url = f"https://discord.com/channels/{p['guild']}/{p['channel']}/{p['message']}"
    tip = f"{text} · [名單／管理]({url})"
    for row in rows:
        if (row['channel'] == p['channel'] and row['game'] == p['game']
                and p['mode'].strip() and row['mode'].strip().casefold() == p['mode'].strip().casefold()
                and abs(row['start'] - p['start']) <= 1800):
            label = words(i, '附近時段有同玩法約局，可先商量一起玩。', '附近時段有同玩法嘅局，可以先傾吓一齊玩。')
            return tip + f"\n[{label}]({row['url']})"
    return tip


def current_plans(cog, i, checked, end, member, ranks, evidence=None):
    rows = []
    now = cog.book.clock()
    for row, channel in checked:
        # Gateway overwrites may change during later card or history lookups.
        cached = cog.bot.get_channel(row['channel'])
        if (not isinstance(cached, discord.TextChannel) or cached.guild.id != i.guild_id
                or cached.id != row['channel'] or channel.id != row['channel']):
            continue
        current = copy(cached)
        current.guild = channel.guild = member.guild
        if not all(p.view_channel and p.read_message_history and p.send_messages
                   for p in (channel.permissions_for(member), current.permissions_for(member))):
            continue
        p = cog.book.get(row['id'])
        if (p and p['guild'] == i.guild_id and p['channel'] == row['channel']
                and row['url'] == f"https://discord.com/channels/{i.guild_id}/{p['channel']}/{p['message']}"
                and plans.tonight_candidate(p, i.user.id, now, end)
                and all(row[k] == v for k, v in public_status(p).items())
                and tonight_pick(cog, row, i.user.id, now, end)):
            rows.append(dict(row, preferences=context_line(p)))
    if ranks != ALL_GAMES:
        # Frequent channels are computed only among already authorized results.
        order_tonight(cog.book, i, rows)
        club_live_affinity.personalize(cog, member, rows, evidence)
        rows.sort(key=lambda row: ranks.rank(row['channel']))
    else:
        rows.sort(key=lambda row: (row['start'], row['id']))
    return rows


class RoomSnapshot(NamedTuple):
    session: str
    destination: int
    message: int
    game: str
    mode: str
    style: str | None
    status: RoomStatus
    preferences: str


def room(cog, voice, session, beginner):
    """Never infer a game from a room or member name, or treat presence as a vacancy."""
    if (not isinstance(voice, discord.VoiceChannel) or voice.guild.id != config.GUILD_ID
            or not session or not session.get('id') or session.get('ended') is not None
            or any(type(session.get(k)) is not int or session[k] <= 0 for k in ('destination', 'message'))
            or any(session.get(k) for k in ('empty_since', 'missing_card', 'share_waiting', 'dirty',
                                            'voice_invite', 'analytics_test', 'test', 'is_test'))
            or not any(not m.bot for m in voice.members)):
        return None
    if reserved_channel(voice):
        cards = cog.bot.get_cog('SquadCards')
        if not cards or voice_destination(voice, route_table(cards.state.get('settings') or {})) != session['destination']:
            return None
    p = None
    if session.get('plan_id'):
        p = cog.book.get(session['plan_id'])
        if (not p or p['status'] != 'live' or p.get('voice') != voice.id
                or p['guild'] != config.GUILD_ID or p.get('session') != session['id']
                or p['channel'] != session['destination'] or p['message'] != session['message']
                or any(p.get(k) for k in ('analytics_test', 'test', 'is_test', 'unavailable'))):
            return None
        game, mode, style = p['game'], p['mode'], p.get('play_style')
    else:
        profile = squad_modes.voice_profile(voice, session)
        game = session.get('game') or squad_modes.GAME_LABELS.get(profile, profile)
        mode, style = session.get('mode', ''), session.get('play_style')
    if not isinstance(game, str) or not game.strip() or not isinstance(mode, str):
        return None
    if beginner and style != 'beginner':
        return None
    return RoomSnapshot(session['id'], session['destination'], session['message'], game, mode, style,
                        room_status(voice, session, game, p), context_line(p) if p else '')


def accessible(voice, member):
    perms = voice.permissions_for(member)
    return perms.view_channel and perms.connect


async def check_rooms(cog, i, cards, beginner, ranks, *, channel_id=None, game=None):
    if cards is None or not cog.bot.is_ready():
        raise plans.AccessError('temporary_failure')
    checked = []
    candidates = []
    for key, session in cards.state['sessions'].items():
        if channel_id is not None and session.get('destination') != channel_id:
            continue
        snapshot = room(cog, cog.bot.get_channel(int(key)), session, beginner)
        if snapshot and (game is None or snapshot.game == game):
            candidates.append((key, session, snapshot))
    # Rank before the lookup cap so a full room cannot crowd out a usable one.
    candidates.sort(key=lambda item: (PRIORITY[item[2].status.availability], ranks.rank(item[2].destination)))
    for key, session, snapshot in candidates[:ROOM_CHECKS]:
        voice_id = int(key)
        destination, message = snapshot.destination, snapshot.message
        try:
            member, text = await plans.source(cog, i.guild, i.user.id,
                dict(guild=i.guild_id, channel=destination, message=message))
            voice = copy(await i.guild.fetch_channel(voice_id))
            if not isinstance(voice, discord.VoiceChannel) or voice.guild.id != i.guild_id or voice.id != voice_id:
                continue
            voice.guild = member.guild
            if text.id == destination and accessible(voice, member) and room(cog, voice, session, beginner) == snapshot:
                checked.append((key, snapshot, text, voice))
        except plans.AccessError as exc:
            if exc.reason == 'temporary_failure':
                raise
        except (discord.NotFound, discord.Forbidden):
            continue
    return checked


def unique_room_card(cards, key, snapshot):
    # Include rooms outside the viewer's filters, permissions and lookup cap.
    owners = [(other, session.get('id')) for other, session in cards.state['sessions'].items()
              if session.get('ended') is None and session.get('destination') == snapshot.destination
              and session.get('message') == snapshot.message]
    return owners == [(key, snapshot.session)]


def current_rooms(cog, cards, checked, beginner, member, *, for_board=False):
    if not cog.bot.is_ready() or cog.bot.get_cog('SquadCards') is not cards:
        return None
    rooms = []
    for key, snapshot, text, fetched in checked:
        # The final entry check may have returned different roles. Both channels
        # are private copies, so rebinding them does not change the guild cache.
        text.guild = fetched.guild = member.guild
        perms = text.permissions_for(member)
        if not perms.view_channel or not perms.read_message_history or not accessible(fetched, member):
            continue
        # A gateway overwrite can revoke access while later lookups are pending.
        cached = cog.bot.get_channel(snapshot.destination)
        if not isinstance(cached, discord.TextChannel) or cached.guild.id != config.GUILD_ID:
            continue
        current = cached.permissions_for(member)
        if not current.view_channel or not current.read_message_history:
            continue
        voice = cog.bot.get_channel(int(key))
        session = cards.state['sessions'].get(key)
        if (room(cog, voice, session, beginner) == snapshot and accessible(voice, member)
                and room(cog, fetched, session, beginner) == snapshot):
            _, dest, message, game, mode, style, status, preferences = snapshot
            if for_board and not unique_room_card(cards, key, snapshot):
                rooms.append(dict(availability='unverified'))
                continue
            item = dict(game=game, mode=mode, play_style=style, channel=dest, preferences=preferences,
                        **status._asdict(), url=f'https://discord.com/channels/{config.GUILD_ID}/{dest}/{message}')
            if for_board:
                item['source'] = (key, snapshot)
            rooms.append(item)
    return rooms


def board(i, beginner, rows, rooms, tip=None, *, welcome=False, verified_guide=False, all_games=False,
          selected=False, numbered_rooms=()):
    intro = words(i, '先看時間和名額，再到原卡決定是否報名。', '先睇時間同名額，再去原卡決定報唔報名。')
    if beginner:
        intro = words(i, '只列明確標示「新手友善」的局。第一次玩可在原卡選「我參加」或「只報名」，也可退出。',
                         '只列明確標示「新手友善」嘅局。第一次玩可以去原卡揀「我參加」或「只報名」，亦可以退出。')
    if all_games:
        scope = words(i, '所有可查看的遊戲，約局按時間排列。', '全部睇到嘅遊戲，約局按時間排。')
    elif selected:
        scope = words(i, '優先顯示目前分區和你選擇的遊戲。', '優先睇而家分區同你揀嘅遊戲。')
        if language(i.user) == 'tw':
            scope = '優先顯示目前專區和你選取的遊戲。'
    else:
        scope = words(i, '先看本區和常用頻道，也可到 <id:customize> 選擇遊戲。',
                         '先睇本區同常用頻道，亦可以去 <id:customize> 揀遊戲。')
    lines = [scope, intro]
    if not all_games:
        lines.append(words(i, '排序也會參考常到場的遊戲、時段和曾同場的發起人。選「全部遊戲」可改按時間排列。',
                              '排序亦會參考常到場嘅遊戲、時段同曾經同場嘅發起人。揀「全部遊戲」可以改按時間排。'))
    if config.GAME_DISCOVERY_ENABLED:
        lines.append(words(i, '按「比對目前遊戲」只查這次分享的遊戲，私人顯示可選專區，不記錄遊玩歷史。',
                              '撳「比對目前遊戲」只查今次分享緊嘅遊戲，私下睇有咩區可以揀，唔留遊玩紀錄。'))
    if welcome:
        lines.append(words(i, '按「先揪人，時間再夾」選擇遊戲，先看看有沒有現成的意向卡。',
                              '撳「先揪人，時間再夾」揀遊戲，先睇吓有冇現成嘅意向卡。'))
    else:
        if verified_guide:
            lines.append(picker_hint(language(i.user) == 'hk'))
        elif rows == [] and rooms == []:
            lines.append(words(i,
                '時間未定？可在遊戲組隊頻道選「先揪人，時間再夾」，確認後才會靜音發布。',
                '未定時間？喺遊戲組隊頻道揀「先揪人，時間再夾」，確認後先會靜音出卡。'))
        lines.append(words(i, '同遊戲配對須雙方在本頻道主動登記才會互見名稱，可隨時撤回。',
                              '同遊戲配對要雙方喺呢個頻道主動登記先會互見名稱，隨時可以撤回。'))
    embed = discord.Embed(title=f'🌱 {FIRST_GAME_LABEL}' if beginner else '🎮 Live Board · 今晚推薦',
                          description='\n'.join(lines), colour=0x4087DE)
    if tip:
        embed.add_field(name=f'📣 我的招募 · {RESCUE_LABEL}', value=tip, inline=False)
    for section, items in [('今晚約局', rows), ('即時語音房', rooms)]:
        if items is None:
            embed.add_field(name=section, inline=False, value=words(i,
                '暫時無法核對，請重新整理。', '暫時核對唔到，請重新整理。'))
        elif not items:
            embed.add_field(name=section, inline=False, value=words(i,
                '這次未找到合適推薦。', '今次未搵到合適推薦。'))
        else:
            for position, item in enumerate(items[:3], 1):
                if item.get('availability') == 'unverified':
                    embed.add_field(name=section, inline=False, value=words(i,
                        '暫時無法核對房況，請重新整理。', '暫時核對唔到房況，請重新整理。'))
                    continue
                if 'start' not in item:
                    number = position if position in numbered_rooms else None
                    name, value = room_field(i, item, number=number)
                    if item.get('preferences'):
                        value += '\n' + item['preferences']
                    embed.add_field(name=name, value=value, inline=False)
                    continue
                mode = clipped(' '.join(item['mode'].split()), 80)
                style = PLAY_STYLES.get(item.get('play_style'))
                places = '招募人數不限' if item['remaining'] is None else words(
                    i, f"尚有 {item['remaining']} 個名額", f"仲有 {item['remaining']} 個位")
                detail = f"<t:{int(item['start'])}:f> · {places}"
                action = words(i, '查看原卡及報名', '睇原卡及報名')
                info = ' · '.join(filter(None, (mode, style)))
                link = f"[{action}]({item['url']})"
                embed.add_field(name=f"📅 今晚約局 · {clipped(' '.join(item['game'].split()), 64)}",
                                value='\n'.join(filter(None, (detail, info, item.get('preferences'), link))), inline=False)
    summary = words(i, '截至下個 04:00（UTC+8）· 各選最多三項 · 瀏覽不會報名或通知',
                       '截至下個 04:00（UTC+8）· 各選最多三項 · 瀏覽唔會報名或通知')
    entry = '歡迎卡「今晚玩什麼？」' if welcome else '「我的俱樂部 → 即時看板」'
    if verified_guide:
        entry = GUIDE_ENTRY
    hint = words(i, f'3 分鐘後首次操作只會更新看板。按鈕失效時，請從{entry}重開。',
                    f'3 分鐘後再撳只會更新看板。撳唔到就由{entry}再開。')
    embed.set_footer(text=f'{summary}\n{hint}')
    return embed


async def open_live(cog, i, *, beginner=False, welcome=False, verified_guide=False):
    view = LiveBoard(cog, Source(i.user.id, i.guild_id, i.channel_id), beginner,
                     welcome=welcome, verified_guide=verified_guide)
    await view.show(i, first=True)


class LiveBoard(SafeView):
    def __init__(self, cog, source, beginner, *, welcome=False, verified_guide=False, all_games=False):
        super().__init__(timeout=PRIVATE_VIEW_TIMEOUT)
        self.refresh_at = None
        self.cog, self.source, self.beginner = cog, source, beginner
        self.welcome, self.all_games = welcome, all_games
        # Private verification replies share only the picker, never the public entry guard.
        self.verified_guide = verified_guide and source.channel == config.WELCOME_CHANNEL_ID
        if not config.GAME_DISCOVERY_ENABLED:
            self.remove_item(self.discover)
        if welcome:
            self.remove_item(self.match)
            self.remove_item(self.back)
        if all_games:
            self.games.label = '返回推薦'
        if beginner:
            self.switch.label = '全部風格'
            self.match.label = '今晚有空'

    async def interaction_check(self, i):
        if (not self.is_finished() and is_private_component(i) and not i.user.bot
                and i.guild is not None and i.guild.id == i.guild_id == self.source.guild == config.GUILD_ID
                and i.user.id == self.source.owner and i.channel_id == self.source.channel):
            if self.refresh_at is not None and self.cog.book.clock() >= self.refresh_at:
                await self._render(i, expired=True)
                return False
            return True
        await i.response.send_message(words(i, '請重新開啟自己的私人選單。', '請重新開啟自己嘅私人選單。'),
                                      ephemeral=True, allowed_mentions=NONE)
        return False

    async def entry(self, i):
        member, channel = await plans.fresh_source(i.guild, i.user.id, i.channel_id)
        if getattr(member, 'pending', True) or channel.id != self.source.channel:
            raise plans.AccessError('denied')
        return member, channel

    async def show(self, i, *, first=False, switch=False, toggle=False):
        # Only the validated public Welcome callback may start a new private
        # response. All later actions must originate from that private board.
        if first and self.welcome:
            if (i.guild is None or i.guild_id != config.GUILD_ID or i.guild.id != i.guild_id
                    or i.channel_id != config.WELCOME_CHANNEL_ID or i.user.bot
                    or i.type != discord.InteractionType.component or not i.message
                    or i.message.flags.ephemeral):
                await i.response.send_message(words(i, '請從歡迎頻道重新開啟。', '請喺歡迎頻道重新開啟。'),
                                              ephemeral=True, allowed_mentions=NONE)
                return
        elif not await self.interaction_check(i):
            return
        await self._render(i, first=first, switch=switch, toggle=toggle)

    async def _render(self, i, *, first=False, switch=False, toggle=False, expired=False):
        await i.response.defer(ephemeral=True, thinking=first)
        cog, beginner, all_games = self.cog, self.beginner != switch, self.all_games != toggle
        try:
            async with asyncio.timeout(BOARD_TIMEOUT):
                member, channel = await self.entry(i)
                ranks = ALL_GAMES if all_games else priorities(cog, member, channel)
                end = tonight_end(cog.book.clock())
                cards = cog.bot.get_cog('SquadCards')
                try:
                    rooms = await check_rooms(cog, i, cards, beginner, ranks)
                except FAILURES:
                    rooms = None
                try:
                    rows, own = await check_plans(cog, i, beginner, ranks)
                except FAILURES:
                    rows = None
                tip = evidence = None
                if not all_games and rows and len(rows) > 1:
                    evidence = await club_live_affinity.prepare(cog, i, member, rows)
                member, channel = await self.entry(i)
                if tonight_end(cog.book.clock()) != end:
                    raise plans.AccessError('cutoff')
                if rows is not None:
                    ranks = ALL_GAMES if all_games else priorities(cog, member, channel)
                    rows = current_plans(cog, i, rows, end, member, ranks, evidence)
                    tip = host_tip(cog, i, channel, member, own, rows)
                if rooms is not None:
                    rooms = current_rooms(cog, cards, rooms, beginner, member, for_board=True)
        except FAILURES:
            error = words(i, '時段已變更或暫時無法核對權限，請從主選單重新開啟。',
                             '時段已變更或者暫時核對唔到權限，請由主選單重新開啟。')
            if self.welcome:
                error = words(i, '請先按「我是人類」完成驗證。如已驗證，請稍後重新開啟看板。',
                                 '請先撳「我是人類」完成驗證。已驗證就請稍後再開看板。')
            await i.edit_original_response(content=error, embed=None, view=None, attachments=[], allowed_mentions=NONE)
            return
        from features.club_room_check import add_checks
        view = LiveBoard(cog, self.source, beginner, welcome=self.welcome,
                         verified_guide=self.verified_guide, all_games=all_games)
        view.refresh_at = min(end, cog.book.clock() + SNAPSHOT_LIFETIME)
        numbered_rooms = add_checks(view, i, rooms)
        embed = board(i, beginner, rows, rooms, tip, welcome=self.welcome, numbered_rooms=numbered_rooms,
                      verified_guide=self.verified_guide, all_games=all_games, selected=bool(ranks.selected))
        art = banner_file(embed, 'harbour', i) if getattr(getattr(i, "app_permissions", None), "embed_links", True) else None
        notice = words(i, '看板已過期，已更新資料。請重新選擇操作。',
                          '看板過咗期，已更新資料。請再揀一次。') if expired else None
        try:
            await i.edit_original_response(content=notice, embed=embed, attachments=[art] if art else [],
                                           view=view, allowed_mentions=NONE)
        except discord.HTTPException as error:
            if not art or (error.status != 413 and error.code not in (40005, 50013)):
                raise
            embed.set_image(url=None)
            await i.edit_original_response(content=notice, embed=embed, attachments=[], view=view,
                                           allowed_mentions=NONE)

    @discord.ui.button(label='全部遊戲')
    async def games(self, i, button):
        await self.show(i, toggle=True)

    @discord.ui.button(label='重新整理')
    async def refresh(self, i, button):
        await self.show(i)

    @discord.ui.button(label=f'🌱 {FIRST_GAME_LABEL}')
    async def switch(self, i, button):
        await self.show(i, switch=True)

    @discord.ui.button(label='更多今晚約局')
    async def more(self, i, button):
        if not await self.interaction_check(i):
            return
        await i.response.defer(ephemeral=True)
        try:
            await self.entry(i)
        except FAILURES:
            await i.edit_original_response(content=words(i, '請從主選單重新開啟。', '請由主選單重新開啟。'),
                                           embed=None, view=None, attachments=[], allowed_mentions=NONE)
            return
        await browse(self.cog, i, tonight=True, beginner=self.beginner)

    @discord.ui.button(label='同遊戲配對／撤回', style=discord.ButtonStyle.primary, row=1)
    async def match(self, i, button):
        if await self.interaction_check(i):
            await open_matching(self.cog, i)

    @discord.ui.button(label='先揪人，時間再夾', row=1)
    async def gather(self, i, button):
        if await self.interaction_check(i):
            if self.welcome or self.verified_guide:
                from features.welcome_board import gather
                await gather(self.cog, i, self.source, verified_guide=self.verified_guide)
                return
            from features.club_gather import preview
            await preview(self.cog, i, self.source)

    @discord.ui.button(label='比對目前遊戲', emoji='🎮', row=1)
    async def discover(self, i, button):
        if await self.interaction_check(i):
            await compare_game(self, i)

    @discord.ui.button(label='返回俱樂部', row=1)
    async def back(self, i, button):
        if await self.interaction_check(i):
            from features.club_hub import open_hub
            await open_hub(i)
