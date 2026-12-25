"""Resolve Helper activity without treating a shared category as a game."""
import discord

import config
from features.central_layout import layout_for
from features.central_voice import requires_binding, room_game

GUIDE_CATEGORY_ID = 1585962097852809239


def _valid_parent(category, expected):
    return bool(category and category.id == expected and category.name.strip()
                and not any(w in category.name.casefold() for w in ("archiv", "封存", "hidden")))


def activity_group(guild, channel, categories):
    """Return a stable key and display name, never a link to a deleted category."""
    if not channel or getattr(channel, "nsfw", False):
        return None
    layout = layout_for(guild)
    parent = channel.category_id
    category = getattr(channel, "category", None)
    if layout:
        if channel.guild.id != guild.id:
            return None
        if parent == GUIDE_CATEGORY_ID:
            return None
        if layout.reserved(channel):
            if not _valid_parent(category, parent):
                return None
            if isinstance(channel, discord.TextChannel) and channel.type == discord.ChannelType.text:
                game = layout.chat(channel)
            elif isinstance(channel, discord.VoiceChannel):
                game = room_game(channel)
            else:
                return None
            return (game.route_id, game.label) if game else None
        if channel.id in config.GAME_GUIDE_FORUM_IDS or requires_binding(channel):
            return None  # Never fall back on a partial or misplaced pair.
        if any(channel.id == g.hub_id for g in layout.games):
            return None
    if parent not in categories or getattr(channel, "name", None) == config.TEMP_VC_HUB_NAME:
        return None
    if category is None and hasattr(guild, "get_channel"):
        category = guild.get_channel(parent)
    return parent, getattr(category, "name", "")


def guide_source(channel):
    """Central forums contribute public help threads, never chat totals."""
    if not layout_for(channel.guild) or channel.category_id != GUIDE_CATEGORY_ID:
        return False
    category = channel.category
    return (channel.id in config.GAME_GUIDE_FORUM_IDS and not channel.nsfw
            and _valid_parent(category, GUIDE_CATEGORY_ID))
