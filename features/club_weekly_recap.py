"""Private weekly public-session recap and own footprints; no new tracking."""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
import time

import discord

import config
from core.card_navigation import MainMenuView
from core.permissions import is_verified_member
from core.private_source import SourceUnavailable, fresh_access
from features.community_outcomes import HK, test_channel, window
from features.language_preferences import language

MAX_ROWS = 2000
MAX_CHANNELS = 32
MAX_PUBLIC_SESSIONS = 5000
MAX_PUBLIC_GROUPS = 16
MAX_PUBLIC_CHANNELS = 16


def own_week(path, guild, owner, now, *, excluded_channels=()):
    """Read only this human's evidence in the last complete Hong Kong week.

    Daily visits retain evidence for a session that started before the week.
    Attendance UNION visits removes their duplicate first-day observation.
    No other person's attendance, private message, game name or plan is read.
    """
    start, end = window('previous_week', now)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                                uri=True, timeout=5)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        since = db.execute("SELECT stamp FROM outcome_meta WHERE key='since'").fetchone()
        if since is None:
            raise ValueError('Observation start unavailable')
        rows = db.execute('''SELECT a.session,a.first_seen,s.source_channel,s.voice_channel
            FROM (
                SELECT session,guild,user,first_seen FROM outcome_attendance
                WHERE guild=? AND user=? AND first_seen>=? AND first_seen<?
                UNION
                SELECT session,guild,user,first_seen FROM outcome_visits
                WHERE guild=? AND user=? AND first_seen>=? AND first_seen<?
            ) a JOIN outcome_sessions s ON s.guild=a.guild AND s.session=a.session
            WHERE s.test=0 AND s.origin IN ('linked','natural')
            AND s.source_channel IS NOT NULL AND s.voice_channel IS NOT NULL
            ORDER BY a.first_seen,a.session LIMIT ?''',
            (guild, owner, start, end, guild, owner, start, end, MAX_ROWS + 1)).fetchall()
    if len(rows) > MAX_ROWS:
        raise ValueError('Weekly evidence exceeds the private recap limit')
    excluded = set(excluded_channels)
    rows = [row for row in rows if row[2] not in excluded and row[3] not in excluded]
    channels = {cid for row in rows for cid in row[2:]}
    if len(channels) > MAX_CHANNELS:
        raise ValueError('Too many sources to verify safely')
    return dict(start=start, end=end, since=since[0], rows=rows)


def public_week(path, guild, now, *, excluded_channels=()):
    """Return bounded source/voice aggregates, never member or session IDs.

    The existing sampler accepts linked/natural only after the existing opening
    flow. Require actual human attendance as well; registrations do not qualify.
    Count a session in its first-observed week, once across all its participants.
    An over-limit sample is unknown, never reported as a complete total.
    """
    start, end = window('previous_week', now)
    excluded = tuple(sorted(set(excluded_channels)))
    where, args = '', []
    if excluded:
        marks = ','.join('?' for _ in excluded)
        where = f' AND s.source_channel NOT IN ({marks}) AND s.voice_channel NOT IN ({marks})'
        args = list(excluded) * 2
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                                uri=True, timeout=1)) as db:
        db.execute('PRAGMA query_only=ON')
        deadline = time.monotonic() + 1
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        rows = db.execute('''SELECT source_channel,voice_channel,COUNT(*) FROM (
            SELECT s.session,s.source_channel,s.voice_channel FROM outcome_sessions s
            WHERE s.guild=? AND s.first_seen>=? AND s.first_seen<?
            AND s.test=0 AND s.origin IN ('linked','natural')
            AND s.source_channel IS NOT NULL AND s.voice_channel IS NOT NULL
            AND EXISTS (SELECT 1 FROM outcome_attendance a
                WHERE a.guild=s.guild AND a.session=s.session AND a.first_seen<?)
            ''' + where + ''' LIMIT ?)
            GROUP BY source_channel,voice_channel LIMIT ?''',
            (guild, start, end, end, *args, MAX_PUBLIC_SESSIONS + 1, MAX_PUBLIC_GROUPS + 1)).fetchall()
    if len(rows) > MAX_PUBLIC_GROUPS or sum(row[2] for row in rows) > MAX_PUBLIC_SESSIONS:
        return dict(status='limited', groups=[])
    return dict(status='ok', groups=rows)


def render_week(data, visible_channels, code='neutral', *, public_channels=(), public_data=None):
    """Only public session totals and personal aggregates; never names or IDs."""
    rows = [row for row in data['rows'] if set(row[2:]) <= set(visible_channels)]
    sessions = {row[0] for row in rows}
    days = sorted({datetime.fromtimestamp(row[1], HK).date() for row in rows})
    stamp = lambda value: datetime.fromtimestamp(value, HK).strftime('%d/%m/%Y %H:%M')
    intro = '上一個完整星期的私人回顧。' if code != 'hk' else '上個完整星期嘅私人回顧。'
    lines = ['📸 **每週俱樂部回顧**', intro,
             f"{stamp(data['start'])} 至 {stamp(data['end'])}（香港時間，不含結束時間）。"]
    # Surface only counts that survived the same fresh authorization as the
    # details below. Missing evidence must never become a prominent zero.
    highlights = []
    total = None
    if public_data is not None and public_data['status'] == 'ok':
        total = sum(count for source, voice, count in public_data['groups']
                    if {source, voice} <= set(public_channels))
        if total:
            highlights.append(f'已核實公開開局 **{total} 場**')
    if days:
        highlights.append(f'你的到場觀測 **{len(days)} 天**')
    if len(days) >= 2 and len(sessions) >= 2:
        highlights.append('🏅 一週再聚（不同天、不同場次）')
    if highlights:
        lines += ['**上週重點**', ' · '.join(highlights),
                  '僅涵蓋下列可核實範圍；到場不等於完成遊戲。']
    lines.append('**上週公開場次**')
    if total is not None:
        if total:
            lines.append(f'已核實公開開局 **{total} 場**；不同會員的同一場只計一次。')
        else:
            lines.append('暫無可顯示的公開場次；不代表俱樂部沒有活動。')
    else:
        lines.append('公開場次暫未能完整核實（資料或核權限制），上週總數未知。')
    lines += ['只涵蓋目前對所有人與你均可讀的來源，非全會總數。',
              '開局＝上週首次觀察到已通過既有開局流程、至少一位真人到場的不同語音場次；不是報名或完成遊戲。',
              '**你的語音足跡**']
    if rows:
        lines += [f'你的語音足跡：**{len(days)} 天 · {len(sessions)} 個不同語音場次**。',
                  '足跡日期：' + '、'.join(day.strftime('%d/%m') for day in days) + '。']
    else:
        lines.append('這一週沒有可顯示的到場觀測；不代表你沒有參與。隨時可從選單開啟「約一局」。')
    lines += [f"觀測起點：{stamp(data['since'])}。",
              '同場重入不重複計場；跨日可計不同天。測試、來源不明及目前無法查看的來源不納入；漏接及未觀測部分未知。',
              '到場不代表完成遊戲、成功組隊或個人共同參與達標。只供你按需查看，不會自動發布。']
    if data['since'] > data['start']:
        lines.append('此週部分或全部早於觀測起點，歷史未補算。')
    return '\n'.join(lines)


async def _eligible(inter):
    if (inter.guild_id != config.GUILD_ID or inter.guild is None
            or inter.guild.id != config.GUILD_ID or inter.user.bot):
        raise SourceUnavailable()
    member, _ = await fresh_access(inter.guild, inter.user.id, inter.channel_id)
    if (getattr(member, 'pending', True) or not is_verified_member(member)):
        raise SourceUnavailable()
    return member


async def _visible(inter, channels, cache=None):
    """Fresh request-scoped checks; each distinct room is fetched only once."""
    if cache is None:
        cache = {}
    visible = set()
    public = set()
    for cid in sorted(channels):
        if cid in cache:
            actor_ok, public_ok = cache[cid]
            if actor_ok:
                visible.add(cid)
            if public_ok:
                public.add(cid)
            continue
        cache[cid] = (False, False)
        try:
            _, channel = await fresh_access(inter.guild, inter.user.id, cid)
        except SourceUnavailable:
            continue  # Denied/deleted/unavailable sources reveal no counts or labels.
        if not test_channel(channel):
            visible.add(cid)
            # Use the same fresh role/overwrite snapshot as actor authorization.
            # A private thread is never public, even if an admin can read it.
            default_role = getattr(channel.guild, 'default_role', None)
            if default_role is not None and not (isinstance(channel, discord.Thread) and channel.is_private()):
                permissions = channel.permissions_for(default_role)
                if permissions.view_channel and permissions.read_message_history:
                    public.add(cid)
            cache[cid] = (True, cid in public)
    return visible, public


async def _read_authorized(inter, cog):
    # An on-demand card must not spend the interaction's lifetime resolving rooms.
    now = time.time()  # One window even when a request crosses Monday midnight.
    data = await asyncio.wait_for(asyncio.to_thread(own_week, cog.store.path, inter.guild_id,
        inter.user.id, now, excluded_channels=cog.excluded), timeout=6)
    try:
        community = await asyncio.wait_for(asyncio.to_thread(public_week, cog.store.path,
            inter.guild_id, now, excluded_channels=cog.excluded), timeout=2)
    except (OSError, sqlite3.Error, ValueError, TimeoutError):
        community = dict(status='unavailable', groups=[])
    channels = {cid for row in data['rows'] for cid in row[2:]}
    cache = {}
    visible, _ = await asyncio.wait_for(_visible(inter, channels, cache), timeout=10)
    public_sources = {cid for source, voice, _ in community['groups'] for cid in (source, voice)}
    public = set()
    if len(public_sources) > MAX_PUBLIC_CHANNELS or len(channels | public_sources) > MAX_CHANNELS:
        community = dict(status='limited', groups=[])
    elif community['status'] == 'ok':
        try:
            async with asyncio.timeout(4):
                _, public = await _visible(inter, public_sources, cache)
        except (SourceUnavailable, OSError, TimeoutError):
            community = dict(status='unavailable', groups=[])
    member = await asyncio.wait_for(_eligible(inter), timeout=3)
    return render_week(data, visible, language(member), public_channels=public, public_data=community)


async def open_weekly_recap(inter):
    """Menu entry; owner is always the current actor, never a caller-supplied ID."""
    await inter.response.defer(ephemeral=True, thinking=True)
    mentions = discord.AllowedMentions.none()
    try:
        await asyncio.wait_for(_eligible(inter), timeout=10)
    except (SourceUnavailable, TimeoutError):
        await inter.followup.send('請使用本人已驗證的會員帳戶，在可查看的社群頻道開啟回顧。',
                                  ephemeral=True, allowed_mentions=mentions)
        return
    cog = inter.client.get_cog('CommunityOutcomes')
    if cog is None:
        await inter.followup.send('回顧的觀測資料暫時無法讀取；缺漏未當作零。',
                                  ephemeral=True, allowed_mentions=mentions)
        return
    try:
        text = await _read_authorized(inter, cog)
    except SourceUnavailable:
        await inter.followup.send('權限已改變，回顧未送出。', ephemeral=True, allowed_mentions=mentions)
        return
    except (OSError, sqlite3.Error, ValueError, TimeoutError):
        await inter.followup.send('回顧的觀測資料暫時無法核實；缺漏未當作零。',
                                  ephemeral=True, allowed_mentions=mentions)
        return
    await inter.followup.send(text, ephemeral=True, allowed_mentions=mentions, view=MainMenuView())
