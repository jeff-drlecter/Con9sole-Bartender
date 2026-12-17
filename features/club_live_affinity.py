"""Request-local Live Board ordering. Observed arrivals never prove gameplay."""
import asyncio
from collections import defaultdict
from contextlib import closing
from copy import copy
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import time

import discord

import config
from core.permissions import is_verified_member
from core.squad_modes import PLAN_MODES
from features.community_outcomes import test_channel
from features.community_play_times import DAYS
from features.squad_plans import HK

MAX_EVENTS = 500
MAX_CHANNELS = 8


def _arrivals(path, guild, actor, now, hosts):
    """Personal first observations per session/day in 28 complete HK days."""
    end = datetime.fromtimestamp(now, HK).replace(hour=0, minute=0, second=0, microsecond=0)
    window = (guild, actor, (end - timedelta(days=DAYS)).timestamp(), end.timestamp())
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=0.25)) as db:
        db.execute('PRAGMA query_only=ON')
        deadline = time.monotonic() + 0.5
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        # One observe() call stamps all humans in the sample identically. A
        # shared session ID alone cannot establish that two visits overlapped.
        placeholders = ','.join('(?)' for _ in hosts)
        rows = db.execute(f'''
            WITH hosts(user) AS (VALUES {placeholders}), own AS (
                SELECT guild,session,first_seen FROM outcome_attendance
                WHERE guild=? AND user=? AND first_seen>=? AND first_seen<?
                UNION
                SELECT guild,session,first_seen FROM outcome_visits
                WHERE guild=? AND user=? AND first_seen>=? AND first_seen<?
            )
            SELECT s.source_channel,s.voice_channel,s.recorded_game,a.first_seen,h.user,a.session
            FROM own a JOIN outcome_sessions s USING(guild,session)
            LEFT JOIN hosts h ON EXISTS (
                SELECT 1 FROM outcome_attendance b
                WHERE b.guild=a.guild AND b.session=a.session AND b.user=h.user AND b.first_seen=a.first_seen
                UNION ALL
                SELECT 1 FROM outcome_visits b
                WHERE b.guild=a.guild AND b.session=a.session AND b.user=h.user AND b.first_seen=a.first_seen
            )
            WHERE s.test=0 AND s.origin IN ('linked','natural')
              AND s.source_channel>0 AND s.voice_channel>0 AND s.session!=''
              AND s.first_seen<=a.first_seen LIMIT ?
        ''', (*hosts, *window, *window, MAX_EVENTS + 1)).fetchall()
    return rows if len(rows) <= MAX_EVENTS else []


def _tickets(sessions, guild, actor):
    """Only a final, sent footprint can serve as an alternate historical source."""
    from core.storage_paths import STATS_DB
    with closing(sqlite3.connect(Path(STATS_DB).resolve().as_uri() + '?mode=ro',
                                 uri=True, timeout=0.25)) as db:
        db.execute('PRAGMA query_only=ON')
        result = {}
        for session in sessions:
            row = db.execute("""
                SELECT p.destination, p.message_id, p.state,
                       json_type(s.names, ?) FROM squad_card_posts p
                LEFT JOIN squad_participant_snapshots s ON s.guild_id=? AND
                    s.channel_id=p.destination AND s.message_id=p.message_id
                WHERE p.session_id=? ORDER BY p.stamp DESC,p.rowid DESC LIMIT 1
                """, (f'$."{actor}"', guild, session + ':footprint')).fetchone()
            if row and row[2:] == ('sent', 'text'):
                result[session] = row[:2]
        return result


async def _closed_sources(cog, i, events, excluded):
    # A transient voice room disappears after the squad ends. The participant
    # snapshot authorizes no data by itself. Recheck the actual bot ticket too.
    missing = {sid: stamp for source, voice, _, stamp, _, sid in events
               if source not in excluded and voice not in excluded
               and cog.bot.get_channel(voice) is None}
    if not missing:
        return {}
    try:
        return await asyncio.to_thread(_tickets, sorted(missing, key=missing.get, reverse=True)[:4],
                                       i.guild_id, i.user.id)
    except (OSError, sqlite3.Error):
        return {}


def _readable(channel, cid, member):
    if (not isinstance(channel, (discord.TextChannel, discord.VoiceChannel))
            or channel.id != cid or channel.guild.id != member.guild.id or test_channel(channel)):
        return False
    # Rebind a private copy to the latest REST roles, never the gateway object.
    checked = copy(channel)
    checked.guild = member.guild
    perms = checked.permissions_for(member)
    return (perms.view_channel and perms.read_message_history
            and (not isinstance(channel, discord.VoiceChannel) or perms.connect))


async def prepare(cog, i, member, checked):
    """Optional, bounded work before the board's final member/source check."""
    outcomes = cog.bot.get_cog('CommunityOutcomes')
    if outcomes is None or not is_verified_member(member) or not cog.bot.is_ready():
        return None
    # Only compare the hosts of this bounded set of authorized original
    # cards. No query for a roster, a peer's other visits or a member name.
    hosts = {p['owner'] for row, _ in checked if (p := cog.book.get(row['id']))
             and p['guild'] == i.guild_id and p['channel'] == row['channel']
             and p['owner'] != i.user.id}
    if not hosts:
        return None
    try:
        async with asyncio.timeout(2):
            events = await asyncio.to_thread(_arrivals, outcomes.store.path, i.guild_id,
                                             i.user.id, cog.book.clock(), hosts)
            excluded = {*outcomes.excluded, config.SQUAD_TEST_CHANNEL_ID}
            tickets = await _closed_sources(cog, i, events, excluded)
            channels = {cid for row in events for cid in row[:2]}
            channels.update(cid for cid, _ in tickets.values())
            candidates = [cid for cid in channels if cid not in excluded
                          and _readable(cog.bot.get_channel(cid), cid, member)]
            if not candidates or len(candidates) > MAX_CHANNELS:
                return None
            fetched = {}
            for cid in sorted(candidates):
                try:
                    fetched[cid] = await i.guild.fetch_channel(cid)
                except (discord.NotFound, discord.Forbidden):
                    continue
            closed = {}
            for session, (cid, mid) in tickets.items():
                channel = fetched.get(cid)
                if not isinstance(channel, discord.TextChannel) or not _readable(channel, cid, member):
                    continue
                try:
                    message = await channel.fetch_message(mid)
                except (discord.NotFound, discord.Forbidden):
                    continue
                if (message.id == mid and message.author.id == cog.bot.user.id and message.embeds
                        and message.embeds[0].title == '🎟️ 本局紀念票 · 已結束'):
                    closed[session] = cid
            return events, fetched, closed
    except (sqlite3.Error, OSError, ValueError, discord.HTTPException, discord.InvalidData, discord.RateLimited):
        return None


def personalize(cog, member, rows, evidence):
    """Stable sort only authorized cards. No evidence or scores enter UI rows."""
    if not evidence or len(rows) < 2 or not is_verified_member(member) or not cog.bot.is_ready():
        return
    events, fetched, closed = evidence
    visible = {cid for cid, channel in fetched.items()
               if _readable(channel, cid, member) and _readable(cog.bot.get_channel(cid), cid, member)}
    games, hours = defaultdict(set), defaultdict(set)
    familiar = set()
    for source, voice, game, stamp, host, session in events:
        if session in closed:
            if (closed[session] not in visible or cog.bot.get_channel(voice) is not None
                    or source not in (voice, closed[session])):
                continue
        elif (source not in visible or voice not in visible
              or not isinstance(fetched[voice], discord.VoiceChannel)):
            continue
        local = datetime.fromtimestamp(stamp, HK)
        if game in PLAN_MODES:
            games[game].add(local.date())
        hours[local.hour].add(local.date())
        if host is not None:
            familiar.add(host)

    def priority(row):
        # One vote per date, including across sessions and repeat visits.
        game_days = len(games[row['game']])
        hour_days = len(hours[datetime.fromtimestamp(row['start'], HK).hour])
        # The final card checks just reloaded the live plan. Do not add its
        # owner or any history to public_status, the view or the embed.
        return (game_days if game_days >= 2 else 0, hour_days if hour_days >= 2 else 0,
                cog.book.get(row['id'])['owner'] in familiar)

    rows.sort(key=priority, reverse=True)
