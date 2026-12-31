"""Exact, per-room Jockie exception. No role grants or guild-wide exemptions."""
from __future__ import annotations

from copy import copy
from dataclasses import dataclass

import discord

JOCKIE = 411916947773587456
P = discord.Permissions
ALLOW = P(connect=True, send_messages=True, embed_links=True).value
REQUIRED = ALLOW | P(view_channel=True, speak=True, use_voice_activation=True).value
# all_channel() in discord.py 2.7.1 omits channel status and events.
CHANNEL = P.all_channel().value | P(set_voice_channel_status=True, manage_events=True, create_events=True).value
DENY = CHANNEL & ~REQUIRED
ROW = (1, JOCKIE, ALLOW, DENY)


def rows(channel):
    return tuple(sorted((o.type, o.id, o.allow, o.deny) for o in channel._overwrites))


def individual(channel):
    return tuple(r for r in rows(channel) if r[:2] == ROW[:2])


@dataclass(frozen=True)
class Projection:
    guild: discord.Guild
    channel_id: int
    parent_id: int
    baseline: tuple

    def matches(self, channel):
        return (channel.guild is self.guild and channel.id == self.channel_id
                and channel.category_id == self.parent_id and not channel.nsfw
                and rows(channel) == tuple(sorted((*self.baseline, ROW))))


# Only the running writer may register a projection. Restart always revokes
# rather than trusting a stored permission as a new grant.
current: Projection | None = None


def original(channel):
    """For identifying the template only. Cleanup must inspect the real rows."""
    if current is None or not current.matches(channel):
        return channel
    result = copy(channel)
    result._overwrites = [o for o in channel._overwrites if not (o.is_member() and o.id == JOCKIE)]
    return result


def overwrite():
    grant = discord.PermissionOverwrite.from_pair(P(ALLOW), P(DENY))
    if tuple(bits.value for bits in grant.pair()) != (ALLOW, DENY):
        raise ValueError('Incomplete permission set')
    return grant
