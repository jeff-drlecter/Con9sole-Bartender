"""Read-only, on-demand voice comparison. Never authorises a deployment."""
from __future__ import annotations

import asyncio
from collections import deque
import logging
import secrets
import time

import aiohttp
import discord

from core.gateway_reader import cache_snapshot

log = logging.getLogger(__name__)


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


class _InventoryError(ValueError):
    """Static failure category only. Never use payload or exception text."""


def _channel_id(value):
    if type(value) is str and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    if type(value) is not int or not 0 < value < 2**64:
        raise _InventoryError('http_id')
    return value


_ROOM_TYPES = (0, 2, 4, 5, 13, 15, 16)
_SERVER_HOME = 20  # https://github.com/Rapptz/discord.py/pull/10553


def _server_home(channels, guild):
    # 2.7.1 drops Server Home from the guild cache. Only recognise a single
    # non-voice home with the same identity in the two raw inventories.
    home = None
    seen = set()
    for row in channels:
        cid = _channel_id(row.get("id"))
        kind = row.get("type")
        if cid in seen or type(kind) is not int or kind not in (*_ROOM_TYPES, _SERVER_HOME):
            raise _InventoryError("unsupported_inventory")
        seen.add(cid)
        if kind != _SERVER_HOME:
            continue
        if (home is not None or guild.get_channel(cid) is not None
                or any(s.channel_id == cid for s in guild.stage_instances)
                or _channel_id(row.get("guild_id", guild.id)) != guild.id
                or type(row.get("flags", 0)) is not int or row.get("flags", 0) & (1 << 17)
                or any(k in row for k in ("bitrate", "user_limit", "rtc_region", "video_quality_mode",
                                          "voice_states", "members", "stage_instance_id"))):
            raise _InventoryError("home_ambiguous")
        home = cid
    return home


def _http_inventory(raw, guild, home):
    # Same endpoint as Guild.fetch_channels, check flags before the SDK
    # converts the response and discards the obfuscated bit.
    rooms = []
    if type(raw) is not list:
        raise ValueError
    if _server_home(raw, guild) != home:
        raise _InventoryError('home_mismatch')
    for row in raw:
        cid = _channel_id(row.get('id'))
        if cid == home:
            if _channel_id(row.get("guild_id")) != guild.id:
                raise _InventoryError('http_guild')
            continue
        # GET /guilds/{id}/channels is scoped to the current guild. For
        # omitted guild_id require a second, exact Gateway object binding.
        # A present but invalid/foreign value must never use this fallback.
        if "guild_id" in row:
            if _channel_id(row["guild_id"]) != guild.id:
                raise _InventoryError('http_guild')
        else:
            cached = guild.get_channel(cid)
            if (cached is None or cached.guild is not guild or cached.id != cid
                    or cached.type is not discord.ChannelType(row["type"])):
                raise _InventoryError('http_unbound')
        if _hidden(row):
            raise _InventoryError('http_hidden')
        if row['type'] in (2, 13):
            cls = discord.VoiceChannel if row["type"] == 2 else discord.StageChannel
            try:
                rooms.append(cls(guild=guild, state=guild._state, data=row))
            except Exception:
                raise _InventoryError('http_shape') from None
    try:
        return _inventory(rooms, guild)
    except Exception:
        raise _InventoryError('http_visibility') from None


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
        # Diagnostic only. No member, room, event payload or wall clock retained.
        self._last_join = self._last_disconnect = -1
        self.pending = None
        self.full_syncs = 0
        self.gap = "waiting_ready"
        self.invalidate()

    def invalidate(self):
        self.revision += 1
        if self.pending is not None and not self.pending[1].done():
            self.pending[1].set_result(False)
        self.socket = None
        self.sequence = None
        self.home = None
        self.baseline = None
        self._member_pending = False
        self._cosmetic_update = False

    def activation_events(self, since):
        return self._last_join > since, self._last_disconnect > since

    def dispatch(self, event, *args):
        if event == "disconnect":
            self.gap = "disconnect"
            self.invalidate()
            self._last_disconnect = self.revision
            return
        if event == "voice_state_update":
            # discord.py dispatches this after socket_event_type advanced the
            # revision. A mute, move, bot or unknown member is not a human join.
            if len(args) == 3:
                member, before, after = args
                room = getattr(after, 'channel', None)
                if (self.baseline is not None and isinstance(member, discord.Member)
                        and member.guild is self.baseline and self.baseline.get_member(member.id) is member
                        and getattr(member, 'bot', None) is False
                        and getattr(before, 'channel', False) is None
                        and isinstance(room, (discord.VoiceChannel, discord.StageChannel))
                        and room.guild is self.baseline and self.baseline.get_channel(room.id) is room
                        and self.baseline._voice_states.get(member.id) is after):
                    self._last_join = self.revision
            return
        if event == "member_update" and self._member_pending:
            # The pinned parser dispatches this synchronously only for a
            # previously cached member. Keep just the comparison result.
            old, new = args
            guild = self.baseline
            self._cosmetic_update = (
                discord.__version__ == "2.7.1" and guild is not None and old.guild is new.guild is guild
                and old.id == new.id != self.bot.user.id and new.bot is False
                and guild.get_member(new.id) is new and new.id not in guild._voice_states
                and old._roles == new._roles and old.pending == new.pending
                and all(guild.get_role(role) is not None for role in new._roles)
                and old.timed_out_until == new.timed_out_until and old._flags == new._flags
            )
            return
        if event != "socket_event_type":
            return
        name = args[0]
        ws = self.bot.ws
        if name == "READY":
            self.gap = "waiting_guild_sync"
            self.invalidate()
            self.socket = ws
        elif ws is None or ws is not self.socket or name == "RESUMED":
            if name == "RESUMED":
                self.gap = "resumed_without_full_sync"
            elif self.socket is not None:
                self.gap = "socket_replaced"
            self.invalidate()
            return
        elif self._member_pending or type(ws.sequence) is not int or self.sequence != ws.sequence:
            self.gap = "dispatch_gap"
            self.invalidate()
            return
        else:
            self.sequence += 1

        if name == "GUILD_MEMBER_UPDATE":
            # No sample is usable until the matching post-parser callback.
            self._member_pending = True
            self._cosmetic_update = False
        elif name.startswith(("GUILD_ROLE_", "CHANNEL_", "GUILD_MEMBER_", "STAGE_INSTANCE_")) or name in (
            "VOICE_STATE_UPDATE", "GUILD_CREATE", "GUILD_DELETE", "GUILD_UPDATE",
        ):
            self.revision += 1
        if name in ("READY", "GUILD_CREATE", "GUILD_DELETE", "VOICE_STATE_UPDATE",
                    "CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE", "GUILD_UPDATE",
                    "GUILD_MEMBER_UPDATE", "GUILD_MEMBER_REMOVE", "GUILD_MEMBER_ADD",
                    "GUILD_ROLE_UPDATE", "GUILD_ROLE_DELETE", "GUILD_ROLE_CREATE",
                    "STAGE_INSTANCE_CREATE", "STAGE_INSTANCE_UPDATE", "STAGE_INSTANCE_DELETE",
                    "GUILD_MEMBERS_CHUNK"):
            # Resolve to None, never the raw event. No asynchronous event
            # handler can run between this callback and the library parser.
            ws.wait_for(name, lambda _: True, lambda data: self._parsed(ws, name, data))

    def _off_call_profile(self, data):
        # The SDK ignores joined_at on update and coerces some absent or
        # malformed values to defaults. Require evidence in the frame too.
        if not self._member_pending or not self._cosmetic_update:
            return False
        uid = _channel_id(data['user']['id'])
        member = self.baseline.get_member(uid)
        joined = data.get('joined_at')
        return (
            _channel_id(data.get('guild_id')) == self.guild_id
            and member is not None and member.id == uid != self.bot.user.id
            and member.bot is False and uid not in self.baseline._voice_states
            and data['user'].get('bot', False) is False
            and type(joined) is str and member.joined_at is not None
            and discord.utils.parse_time(joined) == member.joined_at
            and type(data.get('flags')) is int and data['flags'] == member._flags
            and type(data.get('pending', False)) is bool
            and data.get('mute', False) is False and data.get('deaf', False) is False
            and type(data.get('roles')) is list
            and sorted(_channel_id(role) for role in data['roles']) == list(member._roles)
        )

    def _parsed(self, ws, name, data):
        stage = "gateway_frame"
        try:
            if ws is not self.socket or type(ws.sequence) is not int or ws.sequence < 0:
                self.gap = stage
                self.invalidate()
                return
            if name == "READY":
                self.sequence = ws.sequence
                return
            if ws.sequence != self.sequence:
                self.gap = "sequence_gap"
                self.invalidate()
                return
            if name == "GUILD_MEMBER_UPDATE":
                if not self._off_call_profile(data):
                    self.revision += 1
                self._member_pending = self._cosmetic_update = False
            if name == "GUILD_MEMBERS_CHUNK":
                if self.pending is not None and data.get('nonce') == self.pending[0]:
                    future = self.pending[1]
                    if not future.done():
                        members = data.get('members', [])
                        future.set_result(
                            int(data['guild_id']) == self.guild_id and data.get('chunk_index') == 0
                            and data.get('chunk_count') == 1 and len(members) == 1
                            and int(members[0]['user']['id']) == self.bot.user.id
                            and members[0]['user'].get('bot') is True
                        )
                return
            if self.home is not None and name.startswith(("CHANNEL_", "STAGE_INSTANCE_")):
                key = "channel_id" if name.startswith("STAGE_INSTANCE_") else "id"
                if _channel_id(data.get(key)) == self.home:
                    self.gap = "home_changed"
                    self.baseline = None
                    return
            if name.startswith("STAGE_INSTANCE_"):
                return
            if name.startswith(("CHANNEL_", "GUILD_ROLE_", "GUILD_MEMBER_")) or name == "GUILD_UPDATE":
                if int(data.get("guild_id", data.get("id", 0))) != self.guild_id:
                    return
                if name.startswith("CHANNEL_"):
                    if _hidden(data) or data["type"] not in _ROOM_TYPES:
                        self.gap = "inventory_changed"
                        self.baseline = None
                if name.startswith("GUILD_MEMBER_") and int(data['user']['id']) != self.bot.user.id:
                    return
                if self.baseline is not None:
                    stage = "visibility_changed"
                    _inventory(self.baseline.voice_channels + self.baseline.stage_channels, self.baseline)
                return
            if name == "VOICE_STATE_UPDATE":
                stage = "voice_state"
                if int(data["guild_id"]) != self.guild_id:
                    return
                guild = self.bot.get_guild(self.guild_id)
                state = guild._voice_states.get(int(data["user_id"]))
                # discord.py can interpret an unresolved channel as a departure.
                if data["channel_id"] is None:
                    if state is not None:
                        self.gap = stage
                        self.invalidate()
                elif state is None or state.channel.id != int(data["channel_id"]):
                    self.gap = stage
                    self.invalidate()
                return
            if int(data["id"]) != self.guild_id:
                return
            self.baseline = None
            self.home = None
            self.gap = "guild_unavailable"
            if name == "GUILD_DELETE" or data.get("unavailable"):
                return
            self.gap = stage = "initial_states"
            guild = self.bot.get_guild(self.guild_id)
            states = data["voice_states"]
            if type(states) is not list or len(states) != len(guild._voice_states):
                return
            for state in states:
                if guild._voice_states[int(state["user_id"])].channel.id != int(state["channel_id"]):
                    return
            self.gap = stage = "initial_inventory"
            if type(data["channels"]) is not list:
                return
            self.home = _server_home(data["channels"], guild)
            if self.home is not None and any(
                _channel_id(stage_row["channel_id"]) == self.home for stage_row in data.get("stage_instances", [])
            ):
                self.gap = "home_ambiguous"
                return
            if any(map(_hidden, data["channels"])):
                self.gap = "obfuscated_inventory"
                return
            raw = sorted((int(ch["id"]), ch["type"]) for ch in data["channels"] if ch["type"] in (2, 13))
            if raw == sorted((c.id, c.type.value) for c in guild.voice_channels + guild.stage_channels):
                stage = "initial_visibility" if guild.me else "missing_self"
                _inventory(guild.voice_channels + guild.stage_channels, guild)
                self.gap = "not_current"
                self.baseline = guild
                self.full_syncs += 1
        except Exception:
            self.gap = stage
            self.invalidate()

    def _coverage_gap(self, guild, revision):
        bot = self.bot
        ws = self.socket
        if self._member_pending:
            return "scope_pending"
        if revision != self.revision:
            return "scope_revision"
        if (guild is None or guild is not self.baseline or guild is not bot.get_guild(self.guild_id)
                or guild.unavailable is not False):
            return "scope_guild"
        if ws is None or ws is not bot.ws or ws.open is not True:
            return "scope_socket"
        if type(ws.sequence) is not int or ws.sequence != self.sequence:
            return "scope_sequence"
        if not bot.is_ready() or bot.is_closed():
            return "scope_ready"
        if not all(getattr(bot.intents, flag) is True for flag in ('guilds', 'members', 'voice_states')):
            return "scope_intents"
        if guild.me is None or guild.me.id != bot.user.id:
            return "scope_identity"
        if ws.is_ratelimited():
            return "scope_rate_limit"
        return None

    def _current(self, guild, revision):
        return self._coverage_gap(guild, revision) is None

    def current_revision(self) -> int | None:
        """Require an idle local receiver. Cannot see events still in transit."""
        if self.pending is not None or not self._current(self.baseline, self.revision):
            return None
        # These are private to the pinned transports. A missing attribute
        # also fails the probe closed. Never drain the queue or inspect frames.
        ws = self.socket
        sock = ws.socket
        queue = sock._reader
        if (aiohttp.__version__ != "3.14.5" or discord.__version__ != "2.7.1"
                or sock._waiting is not True or sock._closing is not False
                or queue.is_eof() is not False or queue.exception() is not None
                or queue._protocol._reading_paused is not False or queue._stalled_reader is not None
                or type(queue._buffer) is not deque or queue._buffer or queue._size != 0
                or ws._decompressor.COMPRESSION_TYPE != "zlib-stream"
                or type(ws._decompressor.buffer) is not bytearray or ws._decompressor.buffer):
            return None
        return self.revision

    async def _round_trip(self):
        # Own this nonce explicitly. Cancelling Guild.query_members before
        # the SDK's 30 s timeout leaves an orphaned ChunkRequest.
        if self.pending is not None:
            return False
        nonce = secrets.token_hex(16)
        future = asyncio.get_running_loop().create_future()
        self.pending = (nonce, future)
        try:
            await self.socket.request_chunks(self.guild_id, limit=1, user_ids=[self.bot.user.id],
                                             presences=False, nonce=nonce)
            return await future
        finally:
            self.pending = None
            future.cancel()

    async def read_count(self) -> int | None:
        """Compare fresh HTTP inventory and two Gateway samples around a nonce round trip."""
        revision, guild = self.revision, self.baseline
        start = time.monotonic()
        stage = "not_current"
        sampled = False
        try:
            async with asyncio.timeout(3):
                if not self._current(guild, revision):
                    return None
                stage = "http_unavailable"
                raw = await guild._state.http.get_all_guild_channels(guild.id)
                if guild is not self.baseline:
                    return None
                try:
                    stage = "http_inventory"
                    inventory = _http_inventory(raw, guild, self.home)
                    stage = "inventory_mismatch"
                    if inventory != _inventory(guild.voice_channels + guild.stage_channels, guild):
                        raise ValueError
                except _InventoryError as exc:
                    self.gap = exc.args[0]
                    self.baseline = None
                    return None
                except Exception:
                    self.gap = stage
                    self.baseline = None
                    return None
                stage = "scope_changed"
                gap = self._coverage_gap(guild, revision)
                if gap is not None:
                    stage = gap
                    return None
                stage = "cache_incomplete"
                first = cache_snapshot(guild, self.guild_id, inventory)
                if first is None:
                    return None
                # Request only our own Bot on the same Gateway.
                before = self.sequence
                stage = "gateway_round_trip"
                if not await self._round_trip():
                    return None
                await asyncio.sleep(0)
                stage = "sample_changed"
                if not self._current(guild, revision) or self.sequence <= before:
                    return None
                if cache_snapshot(guild, self.guild_id, inventory) != first:
                    return None
                if 0 <= time.monotonic() - start < 3:
                    sampled = True
                    return first[1]
                stage = "expired"
        except Exception:
            # Never log responses, identifiers, permissions or exception bodies.
            return None
        finally:
            if not sampled:
                # Locally distinguish coverage failures using fixed categories
                # only, on demand. No event name, payload, exception or count.
                log.warning("Voice coverage unknown at %s", self.gap if self.baseline is None else stage)
        return None
