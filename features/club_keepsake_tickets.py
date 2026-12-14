"""Member-initiated keepsakes derived from existing observations, with anonymous previews."""
import asyncio
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import time

import discord

from core.card_navigation import MainMenuButton
from core.private_source import SourceUnavailable
from core.ui import SafeView
from features.card_art import banner_file
from features.community_outcomes import HK
from features.language_preferences import language
from features.menu_actions import is_private_component

MAX_MATCHES = 4000
MAX_CHANNELS = 24
NO_MENTIONS = discord.AllowedMentions.none()
TICKETS = {
    'first': ('首次同行', 'harbour', '在 Con9sole 留下一張首次同行紀念票。'),
    'repeat': ('再次同隊', 'arena', '在 Con9sole 留下一張再次同隊紀念票。'),
    'anniversary': ('入會週年', 'jade', '在 Con9sole 留下一張入會週年紀念票。'),
}
ART_COLORS = {'harbour': 0x345570, 'arena': 0x755639, 'jade': 0x236551}


def observe_ticket_matches(path, guild, owner, now, *, excluded=()):
    """Read precise shared samples from the existing daily visits, never track anyone."""
    excluded = tuple(sorted(set(excluded)))
    where = ''
    if excluded:
        marks = ','.join('?' for _ in excluded)
        where = f' AND s.source_channel NOT IN ({marks}) AND s.voice_channel NOT IN ({marks})'
    # observe() writes one unrounded first_seen timestamp for the entire snapshot.
    # A shared room, day or session alone cannot establish concurrent presence.
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                                uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        since = db.execute("SELECT stamp FROM outcome_meta WHERE key='since'").fetchone()
        if since is None or since[0] is None or since[0] > now:
            raise ValueError('Observation start unavailable')
        rows = db.execute('''SELECT v.session,p.user,s.source_channel,s.voice_channel
            FROM outcome_visits v
            JOIN outcome_sessions s ON s.guild=v.guild AND s.session=v.session
            JOIN outcome_visits p ON p.guild=v.guild AND p.session=v.session
                AND p.day=v.day AND p.first_seen=v.first_seen AND p.user<>v.user
            WHERE v.guild=? AND v.user=? AND v.first_seen>=? AND v.first_seen<=?
                AND s.test=0 AND s.origin IN ('linked','natural')
                AND s.source_channel IS NOT NULL AND s.voice_channel IS NOT NULL
            ''' + where + ' LIMIT ?',
            (guild, owner, since[0], now, *excluded, *excluded, MAX_MATCHES + 1)).fetchall()
    if len(rows) > MAX_MATCHES or len({cid for row in rows for cid in row[2:]}) > MAX_CHANNELS:
        raise ValueError('Ticket evidence exceeds verification limits')
    return since[0], rows


def voice_awards(rows, visible):
    by_peer = {}
    for session, peer, source, voice in rows:
        if source in visible and voice in visible:
            by_peer.setdefault(peer, set()).add(session)
    awards = {'first'} if by_peer else set()
    if any(len(sessions) >= 2 for sessions in by_peer.values()):
        awards.add('repeat')
    return awards


def anniversary_reached(joined_at, now):
    if joined_at is None or joined_at.tzinfo is None:
        return False
    joined = joined_at.astimezone(HK).date()
    today = datetime.fromtimestamp(now, HK).date()
    try:
        first = joined.replace(year=joined.year + 1)
    except ValueError:  # 29 February reaches its anniversary on 1 March.
        first = joined.replace(year=joined.year + 1, month=3, day=1)
    return today >= first


async def send_private_card(inter, body, view, *, style=None):
    """The same content and controls work with or without artwork permissions."""
    kwargs = dict(view=view, ephemeral=True, allowed_mentions=NO_MENTIONS)
    if style is not None and getattr(getattr(inter, 'app_permissions', None), 'embed_links', False):
        embed = discord.Embed(color=ART_COLORS[style])
        artwork = banner_file(embed, style, inter)
        if artwork is not None:
            try:
                await inter.followup.send(body, embed=embed, file=artwork, **kwargs)
                return
            except discord.HTTPException as exc:
                if exc.status != 413 and exc.code not in (40005, 50013):
                    raise
            finally:
                artwork.close()
    await inter.followup.send(body, **kwargs)


class OwnerView(SafeView):
    def __init__(self, inter):
        super().__init__(timeout=300)
        self.owner, self.guild, self.channel = inter.user.id, inter.guild_id, inter.channel_id

    async def interaction_check(self, inter):
        if (inter.user.id == self.owner and inter.guild_id == self.guild
                and inter.channel_id == self.channel and is_private_component(inter)):
            return True
        await inter.response.send_message('請從本人的每週回顧開啟紀念票。',
                                          ephemeral=True, allowed_mentions=NO_MENTIONS)
        return False


class RecapView(OwnerView):
    def __init__(self, inter):
        super().__init__(inter)
        self.add_item(MainMenuButton())

    @discord.ui.button(label='我的紀念票', emoji='🎟️', style=discord.ButtonStyle.primary)
    async def tickets(self, inter, button):
        await open_tickets(inter)


class PreviewButton(discord.ui.Button):
    def __init__(self, key):
        super().__init__(label=TICKETS[key][0], style=discord.ButtonStyle.primary, row=0)
        self.key = key

    async def callback(self, inter):
        await open_tickets(inter, selected=self.key)


class TicketView(OwnerView):
    def __init__(self, inter, earned=(), *, preview=False):
        super().__init__(inter)
        for key in TICKETS:
            if key in earned:
                self.add_item(PreviewButton(key))
        if preview:
            self.collection.label = '返回紀念票'
        self.add_item(MainMenuButton(row=1))

    @discord.ui.button(label='重新整理', row=1)
    async def collection(self, inter, button):
        await open_tickets(inter)


def render_collection(earned, since, code, *, missing=False):
    lines = ['🎟️ **我的俱樂部紀念票**']
    for key, (title, _, _) in TICKETS.items():
        lines.append(f'**{title}** · ' + ('已收藏' if key in earned else '暫無可核實紀念'))
    lines.append('首次同行需要一場共同語音樣本；再次同隊需要和同一位會員在另一個場次也有共同樣本。')
    if since is not None:
        stamp = datetime.fromtimestamp(since, HK).strftime('%d/%m/%Y %H:%M')
        lines.append(f'語音觀測起點：{stamp}（香港時間）。僅涵蓋目前可查看的已觀測場次。')
    else:
        lines.append('語音觀測範圍暫未能核實。')
    lines.append('共同樣本確認語音同場；未觀測的部分、是否在遊戲內同隊或完成遊戲均未知。')
    lines.append('入會週年以目前這次入會日期及香港時間計算。')
    if missing:
        lines.append('這張票目前無法核實，未提供分享預覽。')
    if earned:
        lines.append('撳已收藏嘅票先睇私人預覽，再自己複製分享文字。' if code == 'hk'
                     else '按已收藏的票先看私人預覽，再自行複製分享文字。')
    return '\n'.join(lines)


async def open_tickets(inter, *, selected=None):
    # Reuse the same live membership, current-source permissions and test rules as the recap.
    from features.club_weekly_recap import _eligible, _visible

    await inter.response.defer(ephemeral=True, thinking=True)
    try:
        await asyncio.wait_for(_eligible(inter), timeout=5)
        now = time.time()
        earned, since = set(), None
        cog = inter.client.get_cog('CommunityOutcomes')
        if cog is not None:
            try:
                observation_start, rows = await asyncio.wait_for(asyncio.to_thread(
                    observe_ticket_matches, cog.store.path, inter.guild_id, inter.user.id,
                    now, excluded=cog.excluded), timeout=2)
                channels = {cid for row in rows for cid in row[2:]}
                visible, _ = await asyncio.wait_for(_visible(inter, channels), timeout=8)
                earned = voice_awards(rows, visible)
                since = observation_start
            except (OSError, sqlite3.Error, ValueError, TimeoutError):
                pass  # The independent anniversary can still be verified.
        member = await asyncio.wait_for(_eligible(inter), timeout=3)
    except (SourceUnavailable, OSError, TimeoutError):
        await send_private_card(inter, '會員或來源權限未能核實，請從本人的每週回顧重試。', None)
        return

    if anniversary_reached(getattr(member, 'joined_at', None), now):
        earned.add('anniversary')
    code = language(member)
    if selected in earned:
        title, style, share = TICKETS[selected]
        hint = ('以下係可以複製嘅分享文字。助手唔會代你發送。' if code == 'hk'
                else '下方是可複製的分享文字。助手不會代你發送。')
        await send_private_card(inter, f'**分享預覽｜{title}**\n{hint}\n```\n{share}\n```',
                                TicketView(inter, preview=True), style=style)
        return
    await send_private_card(inter, render_collection(earned, since, code, missing=selected is not None),
                            TicketView(inter, earned))
