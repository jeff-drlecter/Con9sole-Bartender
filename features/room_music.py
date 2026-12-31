"""Owner-initiated single-room access for one verified music application."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from copy import copy
from dataclasses import dataclass

import discord

import config
import utils
from features import central_voice as cv, lounge_voice, music_overlay as acl, tempvc_storage as store
from features.central_layout import GAME_CHATS, layout_for

log = logging.getLogger(__name__)
# Only the original routes. Never opt in newly configured IDs by discovery.
APPROVED_TEMPLATES = frozenset((config.PUBLIC_CHAT_CHANNEL_ID, *GAME_CHATS))
# Retired USE_CLYDE_AI bit in the server's default role. Never write it,
# accept it on an app role or pass it through a channel overwrite.
_LEGACY_DEFAULT = 1 << 47
JOIN_SECONDS = 30
MAX_SECONDS = 1800
BLOCKED = '暫時無法確認房間或音樂助手權限，未開放新授權。'
PENDING = '未確認還原，已暫停新授權，請聯絡管理員。'
STOPPED = '已撤回本房臨時權限。如仍在播放，請在房內使用 Jockie 的 leave 指令。'
GUIDE = ('已開放本房。請於 30 秒內在語音房聊天選取 @Jockie Music 主帳戶（非角色），'
         '輸入 summon。房內隊友也可召用。最多 30 分鐘，可於房控提前撤回。')


def _instance(guild):
    bot = guild.get_member(acl.JOCKIE)
    if (not bot or not bot.bot or bot.pending or bot.is_timed_out() or bot.guild_permissions.administrator
            or len(bot._roles) != 1):
        return None
    role = guild.get_role(bot._roles[0])
    known = discord.Permissions.all().value
    if (not role or not role.managed or not role.is_bot_managed() or role.tags.bot_id != bot.id
            or role.permissions.value & ~known
            or guild.default_role.permissions.value & ~(known | _LEGACY_DEFAULT)):
        return None
    return bot


def game_creation_target(guild, game):
    """Build a new public room only. Never patch existing rooms or their parent."""
    category, grants = cv.creation_target(guild, game)
    me = guild.me
    if (game.chat_id in APPROVED_TEMPLATES and game.chat_id != config.PUBLIC_CHAT_CHANNEL_ID
            and not guild.unavailable and not category.nsfw
            and cv._owns_bot_role(me, guild.get_role(cv._BARTENDER_ROLE))
            and me.guild_permissions.manage_roles and not me.guild_permissions.administrator
            and category.permissions_for(me).manage_roles and _instance(guild)):
        # Discord requires this explicit channel overwrite even to *deny*
        # capabilities the editor does not have (e.g. streaming).
        grants[me].manage_roles = True
    return category, grants


def _can_write(room):
    me = room.guild.me
    if not me or not me.bot or not room.permissions_for(me).manage_roles:
        return False
    # Discord restricts the bits that can be written without an explicit
    # channel Manage Roles grant, including bits we need to deny.
    authority = me.guild_permissions.value | room.category.permissions_for(me).value
    return (room.overwrites_for(me).manage_roles is True
            or any(room.overwrites_for(role).manage_roles is True for role in me.roles)
            or not (acl.ALLOW | acl.DENY) & ~authority)


def _safe_mask(room, bot):
    known = discord.Permissions.all().value
    if any((a | d) & ~known for _, _, a, d in acl.rows(room)):
        return False
    masked = copy(room)
    masked._fill_overwrites(dict(permission_overwrites=[
        dict(type=t, id=i, allow=a, deny=d) for t, i, a, d in (*acl.rows(room), acl.ROW)]))
    before, after = room.permissions_for(bot), masked.permissions_for(bot)
    return (before.view_channel and after.value & acl.CHANNEL == acl.REQUIRED
            and not (before.value ^ after.value) & ~known)


def eligible(room, owner_id, *, active=False):
    if not isinstance(room, discord.VoiceChannel) or not utils.is_temp_vc_id(room.id):
        return False
    guild = room.guild
    layout = layout_for(guild)
    if (not layout or guild.unavailable or room.nsfw or not isinstance(room.category, discord.CategoryChannel)
            or room.category.nsfw or room.category_id != layout.active_category_id
            or guild.get_channel(room.id) is not room or store.creator_id(room.id) != owner_id):
        return False
    chat = utils.TEMP_VC_CHATS.get(room.id)
    if not chat or chat not in APPROVED_TEMPLATES:
        return False
    base = acl.original(room)
    if acl.individual(base) or (active and base is room):
        return False
    member, bot = guild.get_member(owner_id), _instance(guild)
    if (not member or member.bot or member.pending or member.is_timed_out() or not bot
            or not _can_write(room) or not _safe_mask(base, bot)
            or base.permissions_for(bot).connect or not room.permissions_for(member).send_messages):
        return False
    others = set(room.voice_states) - {acl.JOCKIE}
    if (owner_id not in others or not cv.can_join(room, member)
            or not member.voice or member.voice.channel is not room
            or any(not guild.get_member(uid) or guild.get_member(uid).bot for uid in others)
            or (room.user_limit and len(others) >= room.user_limit)):
        return False
    destination = getattr(bot.voice, 'channel', None)
    if ((destination is not None and (not active or destination is not room))
            or (acl.JOCKIE in room.voice_states) != (destination is room)):
        return False
    if store.game_bindings(guild.id).get(room.id) != chat:
        return False
    if chat == config.PUBLIC_CHAT_CHANNEL_ID:
        lounge = lounge_voice.binding(guild)
        return bool(lounge and lounge.room_matches(room) and lounge.allows(room, member))
    game = cv.room_game(room)
    if not game or cv.entry_game(guild.get_channel(game.hub_id), member) != game:
        return False
    try:
        _, grants = game_creation_target(guild, game)
    except ValueError:
        return False
    return (len(grants) == len(base._overwrites) and base.overwrites == grants
            and all(not (o.allow | o.deny) & ~discord.Permissions.all().value for o in base._overwrites))


@dataclass
class Lease:
    room_id: int
    owner: int
    operation: int
    started: float
    joined: bool = False
    join_event_seen: bool = False


class MusicAccess:
    def __init__(self, cog):
        self.cog = cog
        self.lock = asyncio.Lock()
        self.live: Lease | None = None
        self.granting: Lease | None = None
        self.task = None
        self.cleanup = None
        self.tracked = None
        self.expect_echo = False
        self.observe_only = None
        self.interrupted = False

    def ready(self):
        return (not self.cog._unloading and not self.cog._voice_gap.is_set()
                and self.cog.bot.is_ready() is True)

    def action(self, room, owner):
        if not APPROVED_TEMPLATES or not room or not owner or not self.ready():
            return None
        if self.live:
            if (room.id, owner) == (self.live.room_id, self.live.owner):
                return self.live.operation
        elif not self.cleanup and not self.granting:
            try:
                if eligible(room, owner) and not store.pending_music():
                    return 0
            except sqlite3.Error:
                return None
        return None

    def observe_update(self, before, after):
        """A later identical mask cannot restore ownership after a foreign edit."""
        key = self.tracked
        if after.guild.id != config.GUILD_ID:
            return
        if key is None:
            # During the initial GET no write is authorized yet.
            if (self.granting and after.id == self.granting.room_id
                    and acl.individual(before) != acl.individual(after)):
                self.interrupted = True
            return
        if after.id != key[0] or self.observe_only == key:
            return
        old, new = acl.individual(before), acl.individual(after)
        if old == new:
            return
        # The gateway may populate the SDK cache before dispatching this
        # listener. Match the first echo even after we returned the guide.
        if self.expect_echo and not old and new == (acl.ROW,):
            self.expect_echo = False
            return
        self.interrupted = True
        self.observe_only = key
        try:
            if store.pending_music() == key:
                self._disown(key)
        except sqlite3.Error:
            log.warning('Music access ownership changed; awaiting verification')

    def _disown(self, key):
        # Record this before touching SQLite: a busy DB must not make an
        # administrator's subsequent edit look like our own delayed grant.
        self.observe_only = key
        store.confirm_music(*key, rejected=True)

    async def _remove(self, guild, key):
        """Never remove a foreign edit or touch any other overwrite."""
        cid, op = key
        if guild.id != config.GUILD_ID or store.pending_music() != key:
            return False
        if self.observe_only == key:
            self._disown(key)
        try:
            fresh = await guild.fetch_channel(cid)
            if not isinstance(fresh, discord.VoiceChannel) or fresh.id != cid or fresh.guild is not guild:
                return False
            target = acl.individual(fresh)
            result = store.music_result(cid, op)
            if not target and result == 0:
                # A timeout followed by an empty read cannot exclude a late PUT.
                return False
            if target:
                if result == -1 or self.observe_only == key:
                    return False
                if target != (acl.ROW,):
                    self._disown(key)
                    return False
                bot = guild.get_member(acl.JOCKIE)
                if not bot or not bot.bot or not fresh.permissions_for(guild.me).manage_roles:
                    return False
                # No blind second DELETE after an uncertain response. Once we
                # attempt removal only a verified absence may clear the slot.
                self._disown(key)
                await fresh.set_permissions(bot, overwrite=None, reason='Close temporary music access')
                verified = await guild.fetch_channel(cid)
                if (not isinstance(verified, discord.VoiceChannel) or verified.id != cid
                        or verified.guild is not guild or acl.individual(verified)):
                    return False
        except discord.NotFound as exc:
            if exc.code != 10003:
                raise
        self._disown(key)
        store.finish_music(cid, op)
        self.tracked = None
        self.expect_echo = False
        self.observe_only = None
        return True

    def _schedule_cleanup(self):
        if not self.cog._unloading and (self.cleanup is None or self.cleanup.done()):
            self.cleanup = asyncio.create_task(self._retry_cleanup())
            log.warning('Music access cleanup pending; new grants suspended')

    async def _retry_cleanup(self):
        # Only reconcile the single durable reservation. Never retry a grant.
        delay = 2
        try:
            while not self.cog._unloading:
                await asyncio.sleep(delay)
                if await self.recover(self.cog.bot.get_guild(config.GUILD_ID)):
                    return
                if delay == 60:
                    log.warning('Music access still pending; verify room permissions')
                delay = min(delay * 2, 60)
        finally:
            if self.cleanup is asyncio.current_task():
                self.cleanup = None

    async def revoke(self, guild, key):
        self.live = None
        acl.current = None
        try:
            if await self._remove(guild, key):
                if self.cleanup and self.cleanup is not asyncio.current_task():
                    self.cleanup.cancel()
                    self.cleanup = None
                return STOPPED
        except asyncio.CancelledError:
            self._schedule_cleanup()
            raise
        except (discord.DiscordException, OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
            pass
        self._schedule_cleanup()
        return PENDING

    async def recover(self, guild):
        if not guild or guild.id != config.GUILD_ID or guild.unavailable:
            return False
        async with self.lock:
            try:
                key = store.pending_music()
            except sqlite3.Error:
                self._schedule_cleanup()
                return False
            if key and self.tracked is None:
                self.tracked = key
                self.expect_echo = False
            if key and (not self.live or self.interrupted):
                return await self.revoke(guild, key) == STOPPED
            return True

    async def change(self, interaction, cid, owner, previous):
        guild = interaction.guild
        if not guild or guild.id != config.GUILD_ID or interaction.user.id != owner:
            return BLOCKED
        async with self.lock:
            if previous:
                if self.live and (self.live.room_id, self.live.owner, self.live.operation) == (cid, owner, previous):
                    return await self.revoke(guild, (cid, previous))
                return BLOCKED
            if self.live or self.cleanup or store.pending_music() or not self.ready():
                return BLOCKED
            member, room, error = self.cog._get_control_channel(interaction, cid)
            if error or not member or member.id != owner or not eligible(room, owner):
                return BLOCKED
            baseline = acl.Projection(guild, cid, room.category_id, acl.rows(room))
            self.interrupted = False
            lease = Lease(cid, owner, interaction.id, time.monotonic())
            self.granting = lease
            try:
                fresh = await guild.fetch_channel(cid)
            except (discord.DiscordException, OSError):
                return BLOCKED
            finally:
                self.granting = None
            if (self.interrupted or time.monotonic() - lease.started >= JOIN_SECONDS
                    or not isinstance(fresh, discord.VoiceChannel) or fresh.guild is not guild or fresh.id != cid
                    or fresh.user_limit != room.user_limit or self.cog._get_control_channel(interaction, cid)[2]
                    or fresh.category_id != baseline.parent_id or fresh.nsfw or acl.rows(fresh) != baseline.baseline
                    or not self.ready() or not eligible(room, owner) or acl.rows(room) != baseline.baseline
                    or not store.reserve_music(guild.id, cid, owner, utils.TEMP_VC_CHATS[cid], interaction.id)):
                return BLOCKED
            self.granting = lease
            key = (cid, lease.operation)
            self.tracked = key
            self.expect_echo = True
            try:
                try:
                    await fresh.set_permissions(_instance(guild), overwrite=acl.overwrite(),
                                                reason='Temporary music access requested by room owner')
                except discord.HTTPException as exc:
                    if exc.status in (400, 401, 403, 404, 405, 413, 429):
                        # The request was rejected, so even a matching new
                        # row belongs to somebody else. Only check for absence.
                        self._disown(key)
                        result = await self.revoke(guild, key)
                        return BLOCKED if result == STOPPED else result
                    raise
                if self.observe_only == key:
                    return await self.revoke(guild, key)
                store.confirm_music(cid, lease.operation)
                updated = await guild.fetch_channel(cid)
                if isinstance(updated, discord.VoiceChannel) and acl.individual(updated) != (acl.ROW,):
                    self._disown(key)
                if not isinstance(updated, discord.VoiceChannel) or not baseline.matches(updated):
                    return await self.revoke(guild, key)
                # Wait briefly for the matching Gateway update, without rewriting it.
                for _ in range(10):
                    if baseline.matches(room) or self.interrupted:
                        break
                    await asyncio.sleep(.1)
                acl.current = baseline
                if (self.interrupted or not self.ready() or not eligible(room, owner, active=True)
                        or time.monotonic() - lease.started >= JOIN_SECONDS):
                    return await self.revoke(guild, key)
                self.live = lease
                self.task = asyncio.create_task(self._watch(guild, lease))
                return GUIDE
            except asyncio.CancelledError:
                await self.revoke(guild, key)
                raise
            except (discord.DiscordException, OSError, sqlite3.Error, ValueError, TypeError, AttributeError):
                return await self.revoke(guild, key)
            finally:
                self.granting = None

    async def _watch(self, guild, lease):
        while self.live is lease:
            await asyncio.sleep(1)
            await self.check(guild, lease)

    async def check(self, guild, lease):
        async with self.lock:
            if not lease or self.live is not lease or guild.id != config.GUILD_ID:
                return
            room = guild.get_channel(lease.room_id)
            try:
                healthy = self.ready() and not self.interrupted and eligible(room, lease.owner, active=True)
            except (ValueError, TypeError, AttributeError, sqlite3.Error, discord.DiscordException):
                healthy = False
            if healthy:
                present = acl.JOCKIE in room.voice_states
                elapsed = time.monotonic() - lease.started
                if ((lease.joined and present and elapsed < MAX_SECONDS)
                        or (not lease.joined and elapsed < JOIN_SECONDS)):
                    lease.joined |= present
                    return
            await self.revoke(guild, (lease.room_id, lease.operation))
