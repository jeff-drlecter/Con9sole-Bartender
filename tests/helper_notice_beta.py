"""Offline C9-22 prototype. No production imports of this module or real destination."""
import asyncio
import sqlite3
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import discord

from core.sqlite_storage import connect_sqlite
from features.role_audit_reason import parse_role_audit_reason


class HelperNoticeBeta:
    """Mirror the single-guild verification hold, independent of the acting helper.

    Only the fixture calls this after staff_grant succeeds. Never infer success
    from welcome_verification_used (it is written before the role request).
    Pending includes a crash before or after sending. Never reclaim it on startup.
    """

    def __init__(self, fixture_db):
        self.fixture_db = fixture_db
        self.transport = AsyncMock(return_value={})
        # Exercise discord.py serialization against a deliberately permissive
        # default. The preview cannot accept a client, webhook or channel ID.
        state = N(allowed_mentions=discord.AllowedMentions.all(),
                  http=N(send_message=self.transport), create_message=lambda **_: N(id=1))
        self._channel = discord.TextChannel(
            state=state, guild=N(id=1),
            data=dict(id='2', name='synthetic-beta', type=0, position=0, permission_overwrites=[]))

    def reserve(self, member):
        with connect_sqlite(self.fixture_db) as db:
            db.execute('CREATE TABLE IF NOT EXISTS helper_notice_beta '
                       '(member TEXT PRIMARY KEY, state TEXT NOT NULL)')
            return db.execute("INSERT INTO helper_notice_beta VALUES (?, 'pending') "
                              "ON CONFLICT(member) DO NOTHING", (str(member),)).rowcount == 1

    def finish(self, member, state):
        with connect_sqlite(self.fixture_db) as db:
            db.execute("UPDATE helper_notice_beta SET state=? WHERE member=? AND state='pending'",
                       (state, str(member)))

    async def after_success(self, *, actor, member, reason):
        """Use only the completed mock Verified grant, never the preview or UI role cache."""
        audit = parse_role_audit_reason(reason)
        if (not audit or audit.actor_kind != 'helper' or audit.operation != 'verification_grant'
                or type(actor) is not int or audit.actor_id != actor
                or type(member) is not int or not 0 < member < 2**64 or member == actor):
            return
        try:
            if not await asyncio.to_thread(self.reserve, member):
                return
            try:
                await self._channel.send(
                    f'協助員 <@{actor}> 已協助 <@{member}> 完成驗證。 (Beta)',
                    allowed_mentions=discord.AllowedMentions.none(), silent=True)
            except (discord.DiscordException, OSError):
                state = 'needs_review'
            else:
                state = 'simulated'
            await asyncio.to_thread(self.finish, member, state)
        except sqlite3.Error:
            # Do not send without a committed hold or invalidate a successful grant.
            return 'storage_error'
