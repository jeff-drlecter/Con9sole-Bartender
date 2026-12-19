"""Offline only. Count one synchronous cache snapshot, never authorise release."""

import discord


def _snowflake(value):
    return type(value) is int and 0 < value < 2**64


def _rooms(inventory):
    if type(inventory) is not tuple or not inventory:
        return None
    expected = {}
    for slot in inventory:
        if type(slot) is not tuple or len(slot) != 2:
            return None
        kind, room_id = slot
        if (type(kind) is not str or kind not in ('voice', 'stage')
                or not _snowflake(room_id) or room_id in expected):
            return None
        expected[room_id] = kind
    return expected


def cache_snapshot(guild, expected_guild_id, inventory):
    """Internal comparison only. Callers must treat any cache exception as unknown."""
    if discord.__version__ != '2.7.1':
        return None  # Revalidate private projections before changing this pin.
    expected = _rooms(inventory)
    if (not expected or not _snowflake(expected_guild_id) or not _snowflake(guild.id)
            or guild.id != expected_guild_id or guild.unavailable is not False):
        return None
    # afk_channel alone collapses an unresolved reference into "not configured".
    afk = guild._afk_channel_id
    if afk is not None and (not _snowflake(afk) or expected.get(afk) != 'voice'):
        return None
    me = guild.me
    if (me.guild is not guild or me.bot is not True or not _snowflake(me.id)
            or guild.get_member(me.id) is not me):
        return None

    # discord.py 2.7.1 has no public guild-wide map. Room views silently
    # omit unresolved channels. Never substitute those views for this map.
    states = guild._voice_states
    if (type(states) is not dict or not all(map(_snowflake, states))
            or len({id(state) for state in states.values()}) != len(states)):
        return None
    seen = set()
    humans = 0
    occupancy = []
    for kind, channel_type, rooms in (
        ('voice', discord.ChannelType.voice, guild.voice_channels),
        ('stage', discord.ChannelType.stage_voice, guild.stage_channels),
    ):
        if type(rooms) is not list:
            return None
        for room in rooms:
            if (not _snowflake(room.id) or expected.pop(room.id, None) != kind
                    or room.type is not channel_type or room.guild is not guild
                    or guild.get_channel(room.id) is not room
                    or room.permissions_for(me).view_channel is not True):
                return None
            members, local = room.members, room.voice_states
            if (type(members) is not list or type(local) is not dict
                    or len(members) != len(local) or not all(map(_snowflake, local))):
                return None
            occupancy.append((id(room), len(local)))
            for member in members:
                uid = member.id
                if (not _snowflake(uid) or uid in seen or member.guild is not guild
                        or guild.get_member(uid) is not member or type(member.bot) is not bool):
                    return None
                state = states[uid]
                if (local[uid] is not state or member.voice is not state
                        or state.channel is not room):
                    return None
                seen.add(uid)
                humans += not member.bot

    if expected or seen != states.keys():
        return None
    # Object addresses only detect observed cache replacement. They may be
    # reused and cannot prove continuity. Retain no member or voice objects.
    return (id(guild), id(states), afk, tuple(occupancy)), humans


def human_count(guild, expected_guild_id: int, inventory: tuple[tuple[str, int], ...]) -> int | None:
    """Return a count or unknown. No awaits, requests, retained IDs or logs.

    Caller must independently prove the complete voice/stage inventory, cache
    synchronisation, request binding and continuity through use of the result.
    AFK, suppressed and other non-EXP humans count just like everyone else.
    """
    try:
        snapshot = cache_snapshot(guild, expected_guild_id, inventory)
        return None if snapshot is None else snapshot[1]
    except Exception:
        # A failed lookup, unsupported cache shape or permission error is unknown.
        return None
