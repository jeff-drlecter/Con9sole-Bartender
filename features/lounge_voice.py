"""The public lounge keeps its original audience, independently of game roles."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import re

import discord

import config
from features import music_overlay
from features.central_layout import GAME_CHATS, GAME_PARENTS, PRODUCTION, layout_for
from features.central_voice import can_join, requires_binding
import utils
from utils import is_temp_vc_id


@dataclass(frozen=True)
class Lounge:
    category: int
    hub: int
    digest: str

    def covers(self, channel):
        return (getattr(channel, 'category_id', None) == self.category
                or utils.TEMP_VC_CHATS.get(getattr(channel, 'id', None)) == config.PUBLIC_CHAT_CHANNEL_ID
                or getattr(channel, 'id', None) in (config.PUBLIC_CHAT_CHANNEL_ID, self.hub))

    def chat_matches(self, chat):
        if not isinstance(chat, discord.TextChannel) or chat.id != config.PUBLIC_CHAT_CHANNEL_ID:
            return False
        layout = layout_for(chat.guild)
        current = chat.guild.get_channel(chat.id)
        return bool(layout and not chat.guild.unavailable and isinstance(current, discord.TextChannel)
                    and chat.category_id in (self.category, layout.chat_category_id)
                    and current.category_id == chat.category_id
                    and isinstance(current.category, discord.CategoryChannel)
                    and chat.type == current.type == discord.ChannelType.text
                    and not chat.nsfw and not current.nsfw)

    def endpoints(self, guild):
        layout = layout_for(guild)
        category = guild.get_channel(self.category)
        hub = guild.get_channel(self.hub)
        chat = guild.get_channel(config.PUBLIC_CHAT_CHANNEL_ID)
        if (not layout or guild.unavailable or not isinstance(category, discord.CategoryChannel)
                or not self.chat_matches(chat)
                or not isinstance(hub, discord.VoiceChannel) or is_temp_vc_id(hub.id)
                or hub.category_id not in (self.category, layout.hub_category_id)
                or not isinstance(hub.category, discord.CategoryChannel)
                or overwrite_digest(category, hub) != self.digest or room_grants(category) is None):
            return None
        return category, hub

    def destination(self, guild):
        # The original category remains the checked ACL template, even after the move.
        pair = self.endpoints(guild)
        if not pair:
            raise ValueError('暫時無法核對閒聊語音權限。')
        template, hub = pair
        if guild.get_channel(config.PUBLIC_CHAT_CHANNEL_ID).category_id == self.category:
            return template, room_grants(template), None
        layout = layout_for(guild)
        active = guild.get_channel(layout.active_category_id)
        if (hub.category_id != layout.hub_category_id or not isinstance(active, discord.CategoryChannel)
                or active.nsfw):
            raise ValueError('暫時無法核對閒聊開房位置。')
        return active, room_grants(template), config.PUBLIC_CHAT_CHANNEL_ID

    def allows(self, source, member):
        if (not isinstance(member, discord.Member) or member.guild.id != config.GUILD_ID
                or member.bot or member.pending or member.is_timed_out()):
            return False
        guild = member.guild
        pair = self.endpoints(guild)
        if not pair:
            return False
        category, hub = pair
        if source.guild.id != guild.id:
            return False
        if source.id == self.hub:
            if not isinstance(source, discord.VoiceChannel) or source.category_id != hub.category_id:
                return False
        elif source.id == config.PUBLIC_CHAT_CHANNEL_ID:
            if not self.chat_matches(source) or not all(
                    c.permissions_for(member).view_channel for c in (source, guild.get_channel(source.id))):
                return False
        elif is_temp_vc_id(source.id):
            if not self.room_matches(source) or not can_join(guild.get_channel(source.id), member):
                return False
        else:
            current = guild.get_channel(source.id)
            if (not current or current.category_id != self.category or source.category_id != self.category
                    or source.id in GAME_CHATS or requires_binding(source) or requires_binding(current)
                    or not current.permissions_for(member).view_channel):
                return False
        return can_join(category, member) and can_join(hub, member)

    def room_matches(self, room):
        pair = self.endpoints(room.guild)
        if not pair or not is_temp_vc_id(room.id) or room.id == self.hub:
            return False
        current = room.guild.get_channel(room.id)
        marker = utils.TEMP_VC_CHATS.get(room.id)
        if marker is None:
            parent = self.category
        elif marker == config.PUBLIC_CHAT_CHANNEL_ID:
            parent = layout_for(room.guild).active_category_id
        else:
            return False
        return all(isinstance(c, discord.VoiceChannel) and c.category_id == parent and not c.nsfw
                   and isinstance(c.category, discord.CategoryChannel) and not c.category.nsfw
                   and (marker is not None or not requires_binding(c))
                   and raw_grants(music_overlay.original(c)) == raw_grants(pair[0])
                   for c in (room, current))

    def public_pair(self, source, voice):
        pair = self.endpoints(source.guild)
        return bool(pair and self.chat_matches(source) and voice.id == self.hub
                    and voice.category_id == pair[1].category_id
                    and overwrite_digest(pair[0], voice) == self.digest)

    async def pin(self, guild):
        """Rotate existing voice slots only. Never reparent, sync permissions or sort games."""
        layout = layout_for(guild)
        pair = self.endpoints(guild)
        if not pair or pair[1].category_id != layout.hub_category_id:
            return
        expected = {self.hub, *(game.hub_id for game in layout.games)}
        cached = sorted(pair[1].category.voice_channels, key=lambda c: (c.position, c.id))
        if (not cached or cached[0].id == self.hub or {c.id for c in cached} != expected
                or any(is_temp_vc_id(c.id) for c in cached)):
            return
        rows = await guild._state.http.get_all_guild_channels(guild.id)
        group = [r for r in rows if str(r.get('parent_id')) == str(layout.hub_category_id)]
        if (len(group) != len(expected) or any(r.get('type') != 2 for r in group)
                or {int(r['id']) for r in group} != expected):
            return
        fresh = sorted((int(r['position']), int(r['id'])) for r in group)
        current = self.endpoints(guild)
        if (not current or current[1].category_id != layout.hub_category_id
                or fresh != sorted((c.position, c.id) for c in current[1].category.voice_channels)
                or len({pos for pos, cid in fresh}) != len(fresh)):
            return
        # A different raw overwrite snapshot means the binding is no longer approved.
        category = next((r for r in rows if str(r.get('id')) == str(self.category)), None)
        hub = next(r for r in group if int(r['id']) == self.hub)
        if (not category or category.get('type') != 4 or 'permission_overwrites' not in category
                or 'permission_overwrites' not in hub):
            return
        original = discord.CategoryChannel(state=guild._state, guild=guild, data=category)
        doorway = discord.VoiceChannel(state=guild._state, guild=guild, data=hub)
        if overwrite_digest(original, doorway) != self.digest:
            return
        ids = [self.hub] + [cid for pos, cid in fresh if cid != self.hub]
        changes = [dict(id=cid, position=pos) for (pos, old), cid in zip(fresh, ids) if cid != old]
        if changes:
            await guild._state.http.bulk_channel_update(guild.id, changes, reason="Keep lounge above game hubs")


def raw_grants(channel):
    return sorted((o.type, o.id, o.allow, o.deny) for o in channel._overwrites)


def room_grants(category):
    """Reject duplicate, unresolved or lossy SDK conversions before creating any room."""
    grants = category.overwrites
    encoded = []
    for target, overwrite in grants.items():
        if not isinstance(target, (discord.Role, discord.Member)):
            return None
        allow, deny = overwrite.pair()
        encoded.append((int(isinstance(target, discord.Member)), target.id, allow.value, deny.value))
    return grants if sorted(encoded) == raw_grants(category) else None


def overwrite_digest(category, hub):
    # Fingerprint both raw sets separately, including unknown bits and member denies.
    rows = [raw_grants(category), raw_grants(hub)]
    return hashlib.sha256(json.dumps(rows, separators=(',', ':')).encode()).hexdigest()


@lru_cache(maxsize=1)
def parse(raw, layout):
    try:
        data = json.loads(raw)
        if not isinstance(data, list) or len(data) != 3 or not layout:
            raise ValueError
        category, hub, digest = data
        reserved = {config.GUILD_ID, config.PUBLIC_CHAT_CHANNEL_ID, config.TEMPLATE_CATEGORY_ID,
                    config.SQUAD_TEST_CHANNEL_ID, *GAME_CHATS, *GAME_PARENTS,
                    layout.chat_category_id, layout.hub_category_id, layout.active_category_id}
        for game in layout.games:
            reserved.update((game.hub_id, game.chat_id, game.route_id, game.role_id))
        if (any(type(i) is not int or i <= 0 or i in reserved for i in (category, hub))
                or category == hub or not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest)):
            raise ValueError
        return Lounge(category, hub, digest)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid PUBLIC_VOICE_LAYOUT') from exc


def binding(guild):
    if config.PUBLIC_VOICE_LAYOUT and getattr(guild, 'id', None) == config.GUILD_ID:
        return parse(config.PUBLIC_VOICE_LAYOUT, layout_for(guild))
    return None


def for_channel(channel):
    lounge = binding(getattr(channel, 'guild', None))
    return lounge if lounge and lounge.covers(channel) else None


def public_chat(channel):
    """A display name never selects a destination in the shared lane."""
    if (not isinstance(channel, discord.TextChannel) or channel.id != config.PUBLIC_CHAT_CHANNEL_ID
            or getattr(channel.guild, 'id', None) != config.GUILD_ID):
        return False
    lounge = binding(channel.guild)
    if lounge:
        return lounge.chat_matches(channel)
    from core.channel_names import plain_channel_name
    return (not layout_for(channel.guild) and channel.category_id not in GAME_PARENTS
            and channel.category_id != config.TEMPLATE_CATEGORY_ID
            and channel.type == discord.ChannelType.text and not channel.nsfw
            and plain_channel_name(channel.name) == '公海吹水')


if config.PUBLIC_VOICE_LAYOUT:
    # Reject malformed or conflicting deployment settings before enabling any listeners.
    parse(config.PUBLIC_VOICE_LAYOUT, PRODUCTION)
