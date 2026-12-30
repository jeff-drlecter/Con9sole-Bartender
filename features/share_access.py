"""One guild, current text channel only. Recheck both sides of each share."""
from __future__ import annotations

from copy import copy

import discord

import config
from core.audit_monitor import ALERT_CHANNEL
from core.audit_privacy import require_private_audit_channel
from core.permissions import is_server_admin, is_verified_member
from core.private_source import SourceUnavailable, fresh_access
from features.central_layout import GAME_CHATS, GAME_PARENTS
from features.lounge_voice import public_chat
from features.squad_chat_prompt import configured_game
from features.squad_game_chat import excluded_chat_category, reserved_channel

CHATS = {slug: cid for cid, (_, slug, _) in GAME_CHATS.items()}
NONE = discord.AllowedMentions.none()
DENIED = "暫時無法核對權限或分享位置。請在有權使用的頻道重新開啟。"


def staff(member):
    # A similarly named role is never sufficient to publish as the bot.
    return is_server_admin(member) or any(r.id in config.HELPER_ROLE_IDS for r in member.roles)


def _eligible(member):
    return (isinstance(member, discord.Member) and not member.bot and not member.pending
            and not member.is_timed_out() and (staff(member) or is_verified_member(member)))


def _source(cog, channel, game):
    if (not isinstance(channel, discord.TextChannel) or channel.guild.id != config.GUILD_ID
            or channel.type != discord.ChannelType.text or channel.nsfw or not channel.category
            or channel.category_id == config.TEMPLATE_CATEGORY_ID or excluded_chat_category(channel)):
        return False
    if channel.id in GAME_CHATS:
        _, slug, label = GAME_CHATS[channel.id]
        return game in (None, slug) and configured_game(cog, channel) == label
    if channel.id == config.PUBLIC_CHAT_CHANNEL_ID:
        return public_chat(channel)
    if reserved_channel(channel) or channel.category_id in GAME_PARENTS:
        return False
    return channel.id in config.COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS or channel.id == ALERT_CHANNEL


def _read(channel, member):
    p = channel.permissions_for(member)
    return p.view_channel and p.read_message_history


def _post(channel, member, bot):
    p, b = channel.permissions_for(member), channel.permissions_for(bot)
    return (staff(member) and p.send_messages and p.embed_links and p.use_application_commands
            and b.view_channel and b.read_message_history and b.send_messages and b.embed_links)


def viewer(i, game, *, publish=False):
    """Use the clicking member, not the sharer's visibility or an inferred game."""
    try:
        guild = i.guild
        if (i.guild_id != config.GUILD_ID or guild.id != config.GUILD_ID or guild.unavailable
                or not isinstance(i.channel, discord.TextChannel) or i.channel.guild is not guild
                or i.channel.id != i.channel_id or not i.permissions.view_channel
                or not i.permissions.read_message_history):
            return False
        channel = guild.get_channel(i.channel_id)
        cog = i.client.get_cog("Share")
        if (not cog or not _source(cog, channel, game)
                or channel.category_id != i.channel.category_id):
            return False
        target = guild.get_channel(CHATS[game]) if game else None
        if game and not _source(cog, target, game):
            return False
        for member in (i.user, guild.get_member(i.user.id)):
            if (not _eligible(member) or member.guild is not guild or member.id != i.user.id
                    or not _read(channel, member) or (target and not _read(target, member))
                    or (channel.id == ALERT_CHANNEL and not is_server_admin(member))
                    or (publish and not _post(channel, member, guild.me))):
                return False
        return not publish or (i.permissions.send_messages and i.permissions.embed_links
                               and i.permissions.use_application_commands)
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError):
        return False


async def require_read(i, member, game, *, source=None):
    """Check REST membership and overwrites together, including cross-channel launches."""
    if (not _eligible(member) or member.id != i.user.id or member.guild.id != config.GUILD_ID
            or member.guild.owner_id != i.guild.owner_id
            or any(not member.guild.get_role(rid) for rid in (i.guild_id, *member._roles))):
        raise SourceUnavailable()
    # A fetched Guild may have no channel cache. Resolve routing before binding
    # a local copy to its fresh roles for permissions_for; never mutate the cache.
    for cid in dict.fromkeys((i.channel_id, CHATS[game] if game else i.channel_id)):
        current = source if cid == i.channel_id and source is not None else await i.guild.fetch_channel(cid)
        if (current.id != cid or not _source(i.client.get_cog("Share"), current, game)
                or current.category_id != i.guild.get_channel(cid).category_id):
            raise SourceUnavailable()
        bound = copy(current)
        bound.guild = member.guild
        if not _read(bound, member):
            raise SourceUnavailable()


async def destination(i, game):
    """Refresh role grants and channel overwrites before a public write."""
    if not viewer(i, game, publish=True):
        raise SourceUnavailable()
    member, channel = await fresh_access(i.guild, i.user.id, i.channel_id)
    await require_read(i, member, game, source=channel)
    if not _post(channel, member, channel.guild.me):
        raise SourceUnavailable()
    if channel.id == ALERT_CHANNEL:
        if not is_server_admin(member):
            raise SourceUnavailable()
        require_private_audit_channel(channel, admin_only=True)
    if not viewer(i, game, publish=True):
        raise SourceUnavailable()
    return channel


def add_share(view, i, game, kind):
    """Only attach to a private panel. Never transplant its embed or controls."""
    if not viewer(i, game, publish=True):
        return
    button = discord.ui.Button(label="分享到頻道", style=discord.ButtonStyle.primary)
    owner, source = i.user.id, i.channel_id

    async def preview(event):
        cog = event.client.get_cog("Share")
        if (not cog or event.user.id != owner or event.channel_id != source
                or not event.message.flags.ephemeral):
            await event.response.send_message(DENIED, ephemeral=True, allowed_mentions=NONE)
            return
        await cog.preview(event, game, kind)

    button.callback = preview
    view.add_item(button)
