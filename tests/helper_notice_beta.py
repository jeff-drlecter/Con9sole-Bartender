"""Offline C9-22 prototype. No production imports of this module or real destination."""
from types import SimpleNamespace as N
from unittest.mock import AsyncMock

import discord

from features.role_audit_reason import parse_role_audit_reason


class HelperNoticeBeta:
    """One synthetic verification per target per replay, not a live delivery ledger."""

    def __init__(self):
        self.attempts = {}
        self.transport = AsyncMock(return_value={})
        # Exercise discord.py serialization against a deliberately permissive
        # default. The preview cannot accept a client, webhook or channel ID.
        state = N(allowed_mentions=discord.AllowedMentions.all(),
                  http=N(send_message=self.transport), create_message=lambda **_: N(id=1))
        self._channel = discord.TextChannel(
            state=state, guild=N(id=1),
            data=dict(id='2', name='synthetic-beta', type=0, position=0, permission_overwrites=[]))

    async def after_success(self, *, actor, member, reason):
        """Use only the completed mock Verified grant, never the preview or UI role cache."""
        audit = parse_role_audit_reason(reason)
        if (not audit or audit.actor_kind != 'helper' or audit.operation != 'verification_grant'
                or type(actor) is not int or audit.actor_id != actor
                or type(member) is not int or not 0 < member < 2**64 or member == actor
                or member in self.attempts):
            return
        # Reserve before yielding. Errors and missing responses retain the hold.
        self.attempts[member] = 'pending'
        try:
            await self._channel.send(
                f'協助員 <@{actor}> 已協助 <@{member}> 完成驗證。 (Beta)',
                allowed_mentions=discord.AllowedMentions.none(), silent=True)
        except (discord.DiscordException, OSError):
            self.attempts[member] = 'needs_review'
        else:
            self.attempts[member] = 'simulated'
