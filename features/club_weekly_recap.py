"""On-demand, owner-only weekly voice footprints; no posting or new tracking."""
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


def render_week(data, visible_channels, code='neutral', *, public_channels=()):
    """Render only personal aggregates, never identifiers or retention analytics."""
    rows = [row for row in data['rows'] if set(row[2:]) <= set(visible_channels)]
    sessions = {row[0] for row in rows}
    days = sorted({datetime.fromtimestamp(row[1], HK).date() for row in rows})
    stamp = lambda value: datetime.fromtimestamp(value, HK).strftime('%Y-%m-%d %H:%M')
    intro = '這是你上一個完整星期的私人足跡。'
    if code == 'hk':
        intro = '呢度係你上一個完整星期嘅私人足跡。'
    lines = ['📸 **每週俱樂部回顧**', intro,
             f"香港時間 {stamp(data['start'])} 至 {stamp(data['end'])}（不含結束時間）。"]
    if rows:
        lines += [f'你的語音足跡：**{len(days)} 天 · {len(sessions)} 個不同語音場次**。',
                  '足跡日期：' + '、'.join(day.strftime('%d/%m') for day in days) + '。',
                  '謝謝你在俱樂部留下足跡。下次想再聚，可以從選單開啟「約一局」。']
    else:
        lines.append('這一週沒有可顯示的到場觀測；不代表你沒有參與。隨時可從選單開啟「約一局」。')
    public = [row for row in rows if set(row[2:]) <= set(public_channels)]
    lines.append('**共同回憶｜你參與的公開片段**')
    if public:
        public_days = sorted({datetime.fromtimestamp(row[1], HK).date() for row in public})
        lines += [f"可核實公開語音足跡：{len({row[0] for row in public})} 個不同場次，"
                  + '、'.join(day.strftime('%d/%m') for day in public_days) + '。',
                  '只限你有到場、來源及語音房目前對所有人可查看與讀取的片段；不是全會總數。']
    else:
        lines.append('暫無可核實對所有人可見的公開片段；不代表俱樂部沒有活動。')
    lines += [f"觀測起點：{stamp(data['since'])}。",
              '只計本人已記錄的語音到場；同場重入只計一場，跨日到場可計不同天。',
              '來源不明、測試及目前無法查看的來源不納入。抽樣與重啟可能漏接，未觀測部分未知。',
              '到場不代表完成遊戲、成功組隊或個人達成 120 秒共同參與；不讀取對話、相片或私人訊息。',
              '這份回顧只回覆給你，不會自動每週發布。']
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


async def _visible(inter, channels):
    """Current access is checked twice, including immediately before sending."""
    visible = set()
    public = set()
    for cid in sorted(channels):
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
    return visible, public


async def _read_authorized(inter, cog):
    # An on-demand card must not spend the interaction's lifetime resolving rooms.
    async with asyncio.timeout(20):
        data = await asyncio.to_thread(own_week, cog.store.path, inter.guild_id,
                                       inter.user.id, time.time(), excluded_channels=cog.excluded)
        channels = {cid for row in data['rows'] for cid in row[2:]}
        visible, public = await _visible(inter, channels)
        # Never reinstate a source which was unavailable on the first check.
        current_visible, current_public = await _visible(inter, visible)
        visible &= current_visible
        public &= current_public & visible
        member = await _eligible(inter)
        return render_week(data, visible, language(member), public_channels=public)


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
