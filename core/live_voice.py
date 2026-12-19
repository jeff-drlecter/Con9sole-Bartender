"""Read-only, on-demand voice comparison. Never authorises a deployment."""
from __future__ import annotations

import asyncio
import time

import discord

from core.gateway_reader import cache_snapshot


def _hidden(channel):
    # discord.py 2.7.1 does not expose VoiceChannel.flags.
    return channel["type"] in (2, 13) and channel.get("flags", 0) & (1 << 17)


def _inventory(channels, guild):
    rooms = []
    seen = set()
    for room in channels:
        if room.guild is not guild or room.id in seen:
            raise ValueError
        seen.add(room.id)
        if room.type in (discord.ChannelType.voice, discord.ChannelType.stage_voice):
            if not room.permissions_for(guild.me).view_channel:
                raise ValueError
            kind = 'voice' if room.type is discord.ChannelType.voice else 'stage'
            rooms.append((kind, room.id))
    return tuple(sorted(rooms))


class LiveVoice:
    """Track continuity without retaining dispatch payloads or member IDs.

    Pinned discord.py emits socket_event_type synchronously *before* updating
    ws.sequence, then runs its parser and the matching wait_for callbacks.
    An unexpected sequence or lost session needs a new READY + GUILD_CREATE.
    RESUMED alone cannot restore coverage.
    """

    def __init__(self, bot, guild_id):
        self.bot = bot
        self.guild_id = guild_id
        self.revision = 0
        self.invalidate()

    def invalidate(self):
        self.revision += 1
        self.socket = None
        self.sequence = None
        self.baseline = None

    def dispatch(self, event, *args):
        if event == "disconnect":
            self.invalidate()
            return
        if event != "socket_event_type":
            return
        name = args[0]
        ws = self.bot.ws
        if name == "READY":
            self.invalidate()
            self.socket = ws
        elif ws is None or ws is not self.socket or name == "RESUMED":
            self.invalidate()
            return
        elif type(ws.sequence) is not int or self.sequence != ws.sequence:
            self.invalidate()
            return
        else:
            self.sequence += 1

        if name.startswith(("GUILD_ROLE_", "CHANNEL_", "GUILD_MEMBER_", "STAGE_INSTANCE_")) or name in (
            "VOICE_STATE_UPDATE", "GUILD_CREATE", "GUILD_DELETE", "GUILD_UPDATE",
        ):
            self.revision += 1
        if name in ("READY", "GUILD_CREATE", "GUILD_DELETE", "VOICE_STATE_UPDATE",
                    "CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE"):
            # Resolve to None, never the raw event. No asynchronous event
            # handler can run between this callback and the library parser.
            ws.wait_for(name, lambda _: True, lambda data: self._parsed(ws, name, data))

    def _parsed(self, ws, name, data):
        try:
            if ws is not self.socket or type(ws.sequence) is not int or ws.sequence < 0:
                self.invalidate()
                return
            if name == "READY":
                self.sequence = ws.sequence
                return
            if ws.sequence != self.sequence:
                self.invalidate()
                return
            if name.startswith("CHANNEL_"):
                if int(data.get("guild_id", 0)) == self.guild_id and _hidden(data):
                    self.invalidate()
                return
            if name == "VOICE_STATE_UPDATE":
                if int(data["guild_id"]) != self.guild_id:
                    return
                guild = self.bot.get_guild(self.guild_id)
                state = guild._voice_states.get(int(data["user_id"]))
                # discord.py can interpret an unresolved channel as a departure.
                if data["channel_id"] is None:
                    if state is not None:
                        self.invalidate()
                elif state is None or state.channel.id != int(data["channel_id"]):
                    self.invalidate()
                return
            if int(data["id"]) != self.guild_id:
                return
            self.baseline = None
            if name == "GUILD_DELETE" or data.get("unavailable"):
                return
            guild = self.bot.get_guild(self.guild_id)
            states = data["voice_states"]
            if type(states) is not list or len(states) != len(guild._voice_states):
                return
            for state in states:
                if guild._voice_states[int(state["user_id"])].channel.id != int(state["channel_id"]):
                    return
            if type(data["channels"]) is not list or any(map(_hidden, data["channels"])):
                return
            raw = sorted((int(ch["id"]), ch["type"]) for ch in data["channels"] if ch["type"] in (2, 13))
            if raw == sorted((c.id, c.type.value) for c in guild.voice_channels + guild.stage_channels):
                self.baseline = guild
        except Exception:
            self.invalidate()

    def _current(self, guild, revision):
        bot = self.bot
        ws = self.socket
        return (
            revision == self.revision and guild is self.baseline and guild is not None
            and guild is bot.get_guild(self.guild_id) and guild.unavailable is False
            and ws is not None and ws is bot.ws and ws.open is True
            and type(ws.sequence) is int and ws.sequence == self.sequence
            and bot.is_ready() and not bot.is_closed()
            and all(getattr(bot.intents, flag) is True for flag in ('guilds', 'members', 'voice_states'))
            and guild.me.id == bot.user.id and not ws.is_ratelimited()
        )

    async def read_count(self) -> int | None:
        """Compare fresh HTTP inventory and two Gateway samples around a nonce round trip."""
        revision, guild = self.revision, self.baseline
        start = time.monotonic()
        try:
            async with asyncio.timeout(3):
                if not self._current(guild, revision):
                    return None
                inventory = _inventory(await guild.fetch_channels(), guild)
                if not self._current(guild, revision):
                    return None
                first = cache_snapshot(guild, self.guild_id, inventory)
                if first is None:
                    return None
                # Request only our own Bot on the same Gateway. discord.py
                # matches the reply nonce. Never enumerate guild members.
                before = self.sequence
                own = await guild.query_members(user_ids=[self.bot.user.id], cache=False, presences=False)
                if len(own) != 1 or own[0].id != self.bot.user.id or own[0].bot is not True:
                    return None
                await asyncio.sleep(0)
                if not self._current(guild, revision) or self.sequence <= before:
                    return None
                if cache_snapshot(guild, self.guild_id, inventory) != first:
                    return None
                if 0 <= time.monotonic() - start < 3:
                    return first[1]
        except Exception:
            # Never log responses, identifiers, permissions or exception bodies.
            return None
        return None
