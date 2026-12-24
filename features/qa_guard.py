"""Bound QA mutations after Discord's rate limiter, before transport."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

import aiohttp
import discord

from features.qa_layout import ACTIVE_CATEGORY_ID, GAME_ROLES, GUILD_ID, HUB_CATEGORY_ID, HUBS, SAMPLE_IDS

_CONNECT = discord.Permissions(connect=True).value
_PRIVILEGED = discord.Permissions.elevated() | discord.Permissions(
    manage_nicknames=True, manage_events=True, move_members=True, mute_members=True, deafen_members=True,
)


def limited_bot(guild):
    if (not guild or guild.id != GUILD_ID or guild.unavailable or not guild.me or not guild.me.bot
            or guild.me.guild is not guild or not guild.default_role or guild.default_role.guild is not guild):
        return False
    perms = guild.me.guild_permissions
    return not (perms.connect or perms.value & _PRIVILEGED.value)


def _raw_overwrites(channel):
    # The public dict can merge duplicate targets and drop unknown bits.
    # Keep unresolved IDs and reject unrecognised target types.
    raw = getattr(channel, "_overwrites", None)
    if raw is None or any(type(ow.type) is not int or ow.type not in (0, 1) for ow in raw):
        return None
    return raw


def _connect_scope(channel, role=None):
    """Only the bot exception, plus exactly one game role for a hub."""
    guild = channel.guild
    raw = _raw_overwrites(channel)
    if raw is None or channel.permissions_for(guild.default_role).connect:
        return False
    grants = [(ow.type, ow.id) for ow in raw if ow.allow & _CONNECT]
    if role is not None:
        if not any(ow.type == 0 and ow.id == guild.id and ow.deny & _CONNECT for ow in raw):
            return False
        if (0, role.id) not in grants:
            return False
        grants.remove((0, role.id))
    return grants in ([], [(1, guild.me.id)])


def designated(guild, member):
    """Ordinary cached QA members, without guild or category-wide connect."""
    if (not limited_bot(guild) or not isinstance(member, discord.Member)
            or member.bot or member.guild is not guild or guild.get_member(member.id) is not member):
        return False
    perms = member.guild_permissions
    if perms.value & _PRIVILEGED.value or perms.connect or member.is_timed_out():
        return False
    for cid in (HUB_CATEGORY_ID, ACTIVE_CATEGORY_ID):
        category = guild.get_channel(cid)
        if (not isinstance(category, discord.CategoryChannel) or category.guild is not guild
                or category.id != cid or not _connect_scope(category)
                or not category.permissions_for(member).view_channel):
            return False
    return True


def _game_role(guild, hub_id):
    if (not isinstance(hub_id, int) or hub_id not in HUBS or hub_id not in GAME_ROLES
            or not isinstance(guild, discord.Guild) or guild.id != GUILD_ID):
        return None
    role = guild.get_role(GAME_ROLES[hub_id])
    if (not isinstance(role, discord.Role) or role.guild is not guild or role.id != GAME_ROLES[hub_id]
            or role.is_default() or role.managed or role.permissions.connect
            or role.permissions.value & _PRIVILEGED.value
            or role.permissions.value & ~discord.Permissions.all().value
            or not limited_bot(guild)):
        return None
    return role


def can_open(guild, member, hub_id):
    """Require the live game role, a matching hub ACL and effective access."""
    role = _game_role(guild, hub_id)
    if role is None or not designated(guild, member) or member.get_role(role.id) is not role:
        return False
    hub = guild.get_channel(hub_id)
    if (not isinstance(hub, discord.VoiceChannel) or hub.guild is not guild or hub.id != hub_id
            or hub.category_id != HUB_CATEGORY_ID or hub.name != f"{HUBS[hub_id]} 開房"
            or not _connect_scope(hub, role)):
        return False
    for target in (member, guild.me):
        perms = hub.permissions_for(target)
        if not perms.view_channel or not perms.connect:
            return False
    return True


def room_overwrites(guild, hub_id):
    """Send these on creation so a room starts with only its intended grants."""
    role = _game_role(guild, hub_id)
    if role is None:
        return None
    return {
        guild.default_role: discord.PermissionOverwrite(view_channel=True, connect=False),
        role: discord.PermissionOverwrite(connect=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, move_members=True, manage_channels=True),
    }


def secure_room(channel, hub_id):
    if (not isinstance(channel, discord.VoiceChannel) or channel.id in HUBS or channel.id in SAMPLE_IDS
            or channel.category_id != ACTIVE_CATEGORY_ID or channel.guild.get_channel(channel.id) is not channel):
        return False
    expected = room_overwrites(channel.guild, hub_id)
    raw = _raw_overwrites(channel)
    if not expected or not raw or len(raw) != len(expected):
        return False
    required = set()
    for target, overwrite in expected.items():
        allow, deny = overwrite.pair()
        required.add((0 if isinstance(target, discord.Role) else 1, target.id, allow.value, deny.value))
    return {(ow.type, ow.id, ow.allow, ow.deny) for ow in raw} == required


class UnsafeWrite(Exception):
    pass


_pending = ContextVar("qa_voice_write", default=None)


@contextmanager
def single_write(method, path, current):
    # SDK retries 5xx and some transport errors within the same task. A
    # context-local guard leaves its bucket logic and all other tasks intact.
    seen = set()

    def before_send(stage, params):
        if stage in seen or params.method != method or not params.url.path.endswith(path) or not current():
            raise UnsafeWrite()
        seen.add(stage)

    token = _pending.set(before_send)
    try:
        yield
    finally:
        _pending.reset(token)


async def _request_start(session, context, params):
    check = _pending.get()
    if check is not None:
        check("request", params)


async def _before_headers(session, context, params):
    # aiohttp 3.14.5 invokes this before serialising headers, also on its
    # internal reconnect on a reused socket (which has no new request start).
    check = _pending.get()
    if check is not None:
        check("headers", params)


def qa_trace():
    trace = aiohttp.TraceConfig()
    trace.on_request_start.append(_request_start)
    trace.on_request_headers_sent.append(_before_headers)
    return trace
