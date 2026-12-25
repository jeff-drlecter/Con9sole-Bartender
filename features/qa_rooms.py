"""Voice rooms for the isolated QA guild. Never adopt channels by name."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

import discord

from features import qa_guard
from features.qa_guard import UnsafeWrite, limited_bot, single_write
from features.qa_layout import ACTIVE_CATEGORY_ID, GUILD_ID, HUB_CATEGORY_ID, HUBS, SAMPLE_IDS

log = logging.getLogger(__name__)
EMPTY_SECONDS = 120


@dataclass(frozen=True)
class _Room:
    owner: int
    hub: int
    number: int
    # Zero is a reservation, never a Discord target. An inconclusive create
    # must not cause a second room on another event or after a restart.
    channel: int = 0

    @property
    def name(self) -> str:
        return f"{HUBS[self.hub]}｜小隊 {self.number}"


def _category(guild, category_id):
    category = guild.get_channel(category_id)
    if isinstance(category, discord.CategoryChannel) and category.guild is guild and category.id == category_id:
        return category
    return None


def _voice(guild, channel_id, category_id, name):
    channel = guild.get_channel(channel_id)
    if (isinstance(channel, discord.VoiceChannel) and channel.guild is guild and channel.id == channel_id
            and channel_id not in SAMPLE_IDS and channel.category_id == category_id and channel.name == name
            and _category(guild, category_id) is not None):
        return channel
    return None


def _connect(channel, member):
    perms = channel.permissions_for(member)
    return perms.view_channel and perms.connect


def _bot_can(channel, *, manage=False):
    perms = channel.permissions_for(channel.guild.me)
    return perms.view_channel and perms.connect and perms.move_members and (not manage or perms.manage_channels)


class QARooms:
    def __init__(self, directory: Path):
        self._path = directory / "qa_rooms.json"
        self._rooms: dict[int, _Room] = {}
        self._guild: discord.Guild | None = None
        self._bot_id = 0
        self._epoch = 0
        self._closed = False
        self._lock = asyncio.Lock()
        self._timers: dict[int, asyncio.Task] = {}
        self._opening: set[int] = set()
        self._retiring: set[int] = set()
        self._visits: dict[int, int] = {}
        self._creating_in = None
        self._observed = {}

    def _load(self) -> dict[int, _Room]:
        if self._path.parent.is_symlink() or self._path.is_symlink():
            raise ValueError("Unsafe QA room path")
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        if (not isinstance(data, dict) or data.get("guild") != GUILD_ID or data.get("bot") != self._bot_id
                or not isinstance(data.get("rooms"), list)):
            raise ValueError("Unknown QA room ledger")
        rooms = {}
        channels = set()
        for item in data["rooms"]:
            room = _Room(**item)
            if (any(type(value) is not int for value in item.values())
                    or room.owner <= 0 or room.owner in rooms or room.hub not in HUBS or room.number <= 0
                    or room.channel < 0 or room.channel in HUBS or room.channel in SAMPLE_IDS
                    or room.channel in channels):
                raise ValueError("Invalid QA room receipt")
            rooms[room.owner] = room
            if room.channel:
                channels.add(room.channel)
        return rooms

    def _write(self) -> None:
        data = {"guild": GUILD_ID, "bot": self._bot_id, "rooms": [asdict(r) for r in self._rooms.values()]}
        if self._path.parent.is_symlink() or self._path.is_symlink():
            raise OSError("Unsafe QA room path")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self._path.parent, mode="w", delete=False) as tmp:
            try:
                json.dump(data, tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self._path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)

    async def _save(self) -> None:
        # Hold the QA lock while persisting, never block the shared gateway.
        try:
            await asyncio.to_thread(self._write)
        except OSError:
            self.pause()
            log.error("QA rooms paused: could not persist ownership")

    def pause(self) -> None:
        self._epoch += 1
        self._guild = None
        for task in self._timers.values():
            task.cancel()
        self._timers.clear()
        self._visits.clear()

    async def close(self) -> None:
        self._closed = True
        timers = list(self._timers.values())
        self.pause()
        await asyncio.gather(*timers, return_exceptions=True)
        async with self._lock:  # Drain any REST call already in flight.
            self._rooms.clear()

    async def ready(self, guild: discord.Guild) -> bool:
        if not guild or guild.id != GUILD_ID or self._closed:
            return False
        self.pause()
        epoch = self._epoch
        async with self._lock:
            if self._epoch != epoch or not limited_bot(guild):
                return False
            self._bot_id = guild.me.id
            try:
                self._rooms = await asyncio.to_thread(self._load)
            except (OSError, ValueError, TypeError):
                log.error("QA rooms paused: cannot verify ownership ledger")
                return False
            if self._epoch != epoch or not limited_bot(guild):
                return False
            self._guild = guild
            self._retiring.clear()
            for room in self._rooms.values():
                self._watch(guild, room)
            return True

    def _live(self, guild) -> bool:
        return self._guild is guild and limited_bot(guild) and guild.me.id == self._bot_id

    def _target(self, guild, room):
        if room.channel and room.channel not in HUBS and self._rooms.get(room.owner) == room:
            return _voice(guild, room.channel, ACTIVE_CATEGORY_ID, room.name)
        return None

    def reserved(self, guild: discord.Guild, owner: int) -> bool:
        """Only a live ledger can prove the owner is free."""
        return (not self._live(guild) or type(owner) is not int or owner <= 0
                or owner in self._rooms or owner in self._opening or owner in self._retiring)

    def owned(self, guild: discord.Guild, owner: int, hub_id: int) -> discord.VoiceChannel | None:
        """Verify the receipt and room, independent of occupancy and caller access."""
        if not self._live(guild) or type(owner) is not int or type(hub_id) is not int or owner in self._retiring:
            return None
        room = self._rooms.get(owner)
        if not room or room.hub != hub_id:
            return None
        channel = self._target(guild, room)
        if channel and qa_guard.secure_room(channel, hub_id) and _bot_can(channel, manage=True):
            return channel
        return None

    def active(self, guild: discord.Guild, member: discord.Member) -> list[discord.VoiceChannel]:
        if not self._live(guild) or getattr(member, "guild", None) is not guild:
            return []
        viewer = guild.get_member(member.id)
        return [
            channel for room in self._rooms.values()
            if qa_guard.can_open(guild, viewer, room.hub)
            and (channel := self._target(guild, room)) is not None
            and qa_guard.secure_room(channel, room.hub)
            and _connect(channel, viewer) and _connect(channel, guild.me)
            and (not channel.user_limit or len(channel.voice_states) < channel.user_limit
                 or viewer.id in channel.voice_states)
            and any(not occupant.bot for occupant in channel.members)
        ]

    def note_activity(self, before, after):
        """Run synchronously at dispatch, even while a REST call holds the lock."""
        if before.channel == after.channel:
            return
        for channel in (before.channel, after.channel):
            if channel and channel.id in self._visits:
                self._visits[channel.id] += 1

    def _watch(self, guild, room):
        timer = self._timers.pop(room.channel, None)
        if timer:
            timer.cancel()
        channel = self._target(guild, room)
        if channel and not channel.voice_states and not channel.members:
            visits = self._visits.setdefault(room.channel, 0)
            self._timers[room.channel] = asyncio.create_task(self._cleanup(guild, room, visits))

    async def _cleanup(self, guild, room, visits):
        await asyncio.sleep(EMPTY_SECONDS)
        async with self._lock:
            if self._timers.get(room.channel) is not asyncio.current_task():
                return
            self._timers.pop(room.channel)
            if not self._live(guild):
                return
            channel = self._target(guild, room)
            category = _category(guild, ACTIVE_CATEGORY_ID)

            def empty():
                return (self._visits.get(room.channel) == visits and self._live(guild)
                        and channel and category and not channel.voice_states
                        and not channel.members and self._target(guild, room) is channel
                        and _category(guild, ACTIVE_CATEGORY_ID) is category
                        and _bot_can(category, manage=True) and _bot_can(channel, manage=True))

            if not empty():
                return
            # Don't return a cached channel while DELETE is pending or uncertain.
            self._retiring.add(room.owner)
            try:
                with single_write("DELETE", f"/channels/{channel.id}", empty):
                    await channel.delete(reason="QA empty voice room")
            except discord.NotFound as exc:
                if exc.code != 10003:  # Only Unknown Channel proves it is gone.
                    return
            except (UnsafeWrite, discord.HTTPException, OSError):
                log.warning("Could not confirm QA room deletion")
                return
            self._visits.pop(room.channel, None)
            del self._rooms[room.owner]
            await self._save()
            self._retiring.discard(room.owner)

    def _entry(self, guild, owner, hub_id, authorized):
        if not self._live(guild):
            return None
        member = guild.get_member(owner)
        hub = _voice(guild, hub_id, HUB_CATEGORY_ID, f"{HUBS[hub_id]} 開房")
        category = _category(guild, ACTIVE_CATEGORY_ID)
        if (not qa_guard.can_open(guild, member, hub_id) or not hub or not category
                or not _connect(hub, member)
                or not _bot_can(hub) or not _bot_can(category, manage=True)):
            return None
        if authorized is None:
            if not member.voice or member.voice.channel is not hub:
                return None
        elif authorized() is not True:
            return None
        return member, category

    def observe_channel(self, guild, cid):
        # The lock serialises POSTs. Keep even a missing channel (deletion or
        # unknown update) so an earlier REST snapshot cannot resurrect it.
        if guild is not None and guild is self._creating_in:
            self._observed[cid] = guild.get_channel(cid)

    async def _create(self, guild, category, owner, hub_id, authorized):
        overwrites = qa_guard.room_overwrites(guild, hub_id)
        if not overwrites:
            return
        existing = {c.id for c in guild.channels}
        names = {c.name for c in category.channels} | {r.name for r in self._rooms.values()}
        names.update(c.name for c in guild.channels if c.id in SAMPLE_IDS)
        room = _Room(owner, hub_id, 1)
        while room.name in names:
            room = replace(room, number=room.number + 1)
        self._rooms[owner] = room
        await self._save()

        def creatable():
            now = self._entry(guild, owner, hub_id, authorized)
            return (now and now[1] is category and qa_guard.room_overwrites(guild, hub_id) == overwrites
                    and not any(c.name == room.name for c in category.channels))

        if not creatable():
            del self._rooms[owner]
            await self._save()
            return
        try:
            self._creating_in = guild
            with single_write("POST", f"/guilds/{GUILD_ID}/channels", creatable):
                channel = await guild.create_voice_channel(
                    room.name, category=category, overwrites=overwrites, reason="QA voice hub",
                )
            # discord.py 2.7.1 unconditionally inserts its REST result into
            # Guild._channels immediately before returning. Restore the newer
            # gateway view synchronously, before any user of the cache runs.
            if channel.id in self._observed and guild.get_channel(channel.id) is channel:
                latest = self._observed[channel.id]
                if latest is None:
                    guild._remove_channel(channel)
                else:
                    guild._add_channel(latest)
        except (discord.Forbidden, discord.NotFound):
            del self._rooms[owner]
            await self._save()
            return
        except (UnsafeWrite, discord.HTTPException, OSError):
            log.warning("Unconfirmed QA room creation; reservation retained")
            return
        finally:
            self._creating_in = None
            self._observed.clear()
        if (not isinstance(channel, discord.VoiceChannel) or channel.guild is not guild
                or channel.id in existing or channel.id in HUBS or channel.id in SAMPLE_IDS
                or channel.category_id != ACTIVE_CATEGORY_ID or channel.name != room.name):
            log.warning("Unconfirmed QA room identity; reservation retained")
            return
        self._rooms[owner] = replace(room, channel=channel.id)
        await self._save()

    async def _open(self, guild, owner, hub_id, authorized):
        """Called under the shared lock. Only a voice event can request a move."""
        entry = self._entry(guild, owner, hub_id, authorized)
        if not entry:
            return None
        current, category = entry
        if owner not in self._rooms:
            await self._create(guild, category, owner, hub_id, authorized)
        room = self._rooms.get(owner)
        if not room or room.hub != hub_id or not self._live(guild):
            return None
        # Keep ownership-based cleanup even if access changed during creation.
        # Repeated chat requests must not extend the lifetime of an empty room.
        if room.channel not in self._timers:
            self._watch(guild, room)
        channel = self._target(guild, room)
        if not channel:
            return None

        def available():
            now = self._entry(guild, owner, hub_id, authorized)
            latest = self._target(guild, room)
            return (now and now[0] is current and now[1] is category and latest is not None
                    and latest.id == channel.id and qa_guard.secure_room(latest, hub_id)
                    and _bot_can(latest, manage=True) and _connect(latest, current)
                    and (not latest.user_limit or len(latest.voice_states) < latest.user_limit))

        if not available():
            return None
        if authorized is not None:
            return channel
        try:
            with single_write("PATCH", f"/guilds/{GUILD_ID}/members/{owner}", available):
                await current.move_to(channel, reason="QA voice hub")
        except (UnsafeWrite, discord.HTTPException, OSError):
            log.warning("Could not confirm QA room move")

    async def open_from_chat(
        self, member: discord.Member, hub_id: int, authorized: Callable[[], bool], *, fresh: bool = False,
    ) -> discord.VoiceChannel | None:
        """Recheck the chat source throughout creation and never move a member."""
        guild = member.guild
        if not self._live(guild) or hub_id not in HUBS or member.bot or not callable(authorized):
            return None
        epoch = self._epoch
        async with self._lock:
            if epoch != self._epoch or (fresh and self.reserved(guild, member.id)):
                return None
            return await self._open(guild, member.id, hub_id, authorized)

    async def voice_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        guild = member.guild
        if not self._live(guild) or before.channel == after.channel:
            return
        source, destination = before.channel, after.channel
        if any(ch is not None and ch.guild is not guild for ch in (source, destination)):
            return
        hub_id = destination.id if destination else None
        owner = member.id
        entering = not member.bot and hub_id in HUBS and owner not in self._opening
        touched = {ch.id for ch in (source, destination) if ch}
        epoch = self._epoch
        if entering:
            self._opening.add(owner)
        try:
            async with self._lock:
                if epoch != self._epoch or not self._live(guild):
                    return
                for room in self._rooms.values():
                    if room.channel in touched:
                        self._watch(guild, room)
                if entering:
                    await self._open(guild, owner, hub_id, authorized=None)
        finally:
            if entering:
                self._opening.discard(owner)
