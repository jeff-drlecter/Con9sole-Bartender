"""One event-driven reminder per new welcome. Recover only proven refusals."""
import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import logging
import sqlite3
from typing import NamedTuple

import discord

import config
from core.sqlite_storage import connect_sqlite
from core.storage_paths import STATS_DB
from features import welcome_retry
from features.welcome_reminder_card import prepare_reminder
from features.welcome_transport import Attempt, sending
from features.welcome_verification import remembered

log = logging.getLogger(__name__)
DELAY = timedelta(hours=24)


class Welcome(NamedTuple):
    guild: int
    member: int
    joined: str
    message: int


def _utcnow():
    return datetime.now(timezone.utc)


def _key(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def _schedule(row):
    with connect_sqlite(STATS_DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS welcome_reminder (
            guild INTEGER NOT NULL, member INTEGER NOT NULL, joined TEXT NOT NULL,
            message INTEGER NOT NULL, state TEXT NOT NULL,
            PRIMARY KEY (guild, member, joined))""")
        db.execute("""CREATE INDEX IF NOT EXISTS welcome_reminder_waiting
                      ON welcome_reminder(guild, joined) WHERE state='waiting'""")
        db.execute("""INSERT INTO welcome_reminder VALUES (?, ?, ?, ?, 'waiting')
                      ON CONFLICT(guild, member, joined) DO NOTHING""", row)


def _next():
    if not STATS_DB.exists():
        return None
    with connect_sqlite(STATS_DB) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_reminder'").fetchone():
            return None
        row = db.execute("""SELECT guild,member,joined,message FROM welcome_reminder
                            WHERE guild=? AND state='waiting' ORDER BY joined LIMIT 1""",
                         (config.GUILD_ID,)).fetchone()
        return welcome_retry.next_due(db, config.GUILD_ID, config.WELCOME_CHANNEL_ID, row, DELAY)


def _transition(row, old, new):
    with connect_sqlite(STATS_DB) as db:
        return db.execute("""UPDATE welcome_reminder SET state=?
                             WHERE guild=? AND member=? AND joined=? AND message=? AND state=?""",
                          (new, *row, old)).rowcount == 1


def _reserve(row, retry=False):
    # Same database and write lock as self-verification, revocation and Helper grants.
    # No role yet does not imply the member has never been verified.
    with connect_sqlite(STATS_DB) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='welcome_verification_used'").fetchone():
            if db.execute('SELECT 1 FROM welcome_verification_used WHERE member_id=?', (row.member,)).fetchone():
                return False
        return db.execute("""UPDATE welcome_reminder SET state=?
                             WHERE guild=? AND member=? AND joined=? AND message=? AND state=?""",
                          ('retry_reserved' if retry else 'reserved', *row,
                           'retry_checking' if retry else 'checking')).rowcount == 1


class WelcomeReminders:
    def __init__(self, bot):
        self.bot = bot
        self.changed = asyncio.Event()
        self.worker = None

    def start(self):
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def stop(self):
        if self.worker:
            self.worker.cancel()
            with suppress(asyncio.CancelledError):
                await self.worker

    async def schedule(self, member, message):
        joined = member.joined_at
        if (member.bot or member.guild.id != config.GUILD_ID or not isinstance(joined, datetime)
                or joined.tzinfo is None or not timedelta() <= _utcnow() - joined < DELAY
                or type(getattr(message, "id", None)) is not int or message.id <= 0
                or message.channel.id != config.WELCOME_CHANNEL_ID):
            return
        await asyncio.to_thread(_schedule, Welcome(member.guild.id, member.id, _key(joined), message.id))
        self.changed.set()
        # A join callback can outlive its cog while the Welcome send is in flight.
        active = self.bot.get_cog('WelcomeLog')
        if active is not None and active.reminders is not self:
            active.reminders.changed.set()

    async def _deliver(self, row, joined, retry=False):
        due = joined + DELAY
        reserved = 'retry_reserved' if retry else 'reserved'
        entry = self.bot.get_cog('MemberEntry')
        if entry is None or (retry and _utcnow() >= due + welcome_retry.GRACE):
            return

        def current():
            return (self.bot.is_ready() and self.bot.get_cog('MemberEntry') is entry
                    and (not retry or due <= _utcnow() < due + welcome_retry.GRACE))

        async def defer(delay, limited):
            try:
                await asyncio.to_thread(welcome_retry.defer, STATS_DB, row, config.WELCOME_CHANNEL_ID,
                                        retry, due, _utcnow(), delay, limited)
            except sqlite3.Error:
                log.warning('Welcome retry journal unavailable, no retry')
            else:
                self.changed.set()

        async with entry.verification.locks.setdefault(row.member, asyncio.Lock()):
            # Most members already verified. Keep this path entirely local.
            if await asyncio.to_thread(remembered, row.member):
                return
            card = await prepare_reminder(self.bot, row.member, joined, row.message)
            if not card:
                return
            channel, content, view = card
            if (channel.guild.id != config.GUILD_ID or channel.id != config.WELCOME_CHANNEL_ID
                    or not self.bot.is_ready() or _utcnow() < joined + DELAY
                    or not await asyncio.to_thread(_reserve, row, retry)):
                return
            if not current():
                await asyncio.to_thread(_transition, row, reserved, 'skipped')
                return

            def confirm(data):
                author = data['author']
                return (int(data['id']) > row.message and data.get('webhook_id') is None
                        and data['channel_id'] == str(channel.id)
                        and data.get('guild_id', str(row.guild)) == str(row.guild)
                        and author['id'] == str(self.bot.user.id) and author.get('bot') is True
                        and data['type'] == 0 and data['content'] == content
                        and data.get('nonce', f'c9wr:{row.message}') == f'c9wr:{row.message}'
                        and data['mention_everyone'] is False and data['mention_roles'] == []
                        and [user['id'] for user in data['mentions']] == [str(row.member)])

            attempt = Attempt(channel.id, current, defer, confirm)
            try:
                with sending(attempt):
                    await channel.send(content, view=view, nonce=f'c9wr:{row.message}',
                                       allowed_mentions=discord.AllowedMentions(
                                           everyone=False, roles=False, users=[discord.Object(row.member)],
                                           replied_user=False))
            except Exception as exc:
                if attempt.refused(exc):
                    await defer(5, False)
                state = 'needs_review'
            else:
                state = 'sent' if not attempt.started or attempt.confirmed else 'needs_review'
            finally:
                await attempt.finish()
            # A validated 429 can have atomically moved the row while the SDK
            # was asleep. Never overwrite that decision or a new reservation.
            changed = await asyncio.to_thread(_transition, row, reserved, state)
            if changed and state == 'needs_review':
                log.warning('Welcome reminder delivery unconfirmed, no retry')

    async def process_next(self):
        item = await asyncio.to_thread(_next)
        if not item:
            return None
        values, ready, retry = item
        row = Welcome(*values)
        joined = datetime.fromisoformat(row.joined)
        delay = ready - _utcnow().timestamp()
        if delay > 0:
            return delay
        waiting, checking = ('retry_wait', 'retry_checking') if retry else ('waiting', 'checking')
        if await asyncio.to_thread(_transition, row, waiting, checking):
            try:
                await self._deliver(row, joined, retry)
            except Exception:
                log.warning('Welcome reminder eligibility unavailable, no retry')
            finally:
                await asyncio.to_thread(_transition, row, checking, 'skipped')
        return 0

    async def _run(self):
        while True:
            await self.bot.wait_until_ready()
            self.changed.clear()
            try:
                delay = await self.process_next()
            except Exception:
                log.warning('Welcome reminder queue unavailable')
                delay = 300
            if delay == 0:
                continue
            # Wake only for a join, the next due time or a local queue read failure.
            with suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), timeout=delay)
