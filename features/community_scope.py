"""Read-only game scope for an already authorized directory viewer."""
import discord

import config
from core.channel_names import plain_channel_name
from features.community_game import canonical_game
from features.squad_game_chat import central_chat, reserved_channel

# Exact section titles verified against their existing squad destinations.
# Keep these display labels out of shared game matching and voice routing.
_SECTION_TITLES = {
    'EA Apex Legends': 'Apex Legends',
    'The First Descendant 第一繼承者': 'The First Descendant',
}


def _viewer(guild, uid, viewer):
    if (not isinstance(viewer, discord.Member) or viewer.id != uid or viewer.guild.id != guild.id
            or viewer.bot or viewer.pending or viewer.guild.owner_id != guild.owner_id):
        return False
    # permissions_for resolves role bits on the channel's guild. Never let a stale
    # cached grant (including @everyone) win over the freshly fetched role.
    for rid in (guild.id, *viewer._roles):
        cached, current = guild.get_role(rid), viewer.guild.get_role(rid)
        if not cached or not current or cached.permissions != current.permissions:
            return False
    return True


def _visible(guild, channel, viewers):
    if (not isinstance(channel, discord.TextChannel) or channel.guild is not guild
            or channel.id == config.SQUAD_TEST_CHANNEL_ID
            or channel.category_id == config.TEMPLATE_CATEGORY_ID):
        return False
    parent = channel.category
    return (isinstance(parent, discord.CategoryChannel) and parent.guild is guild
            and parent.id == channel.category_id and '測試' not in parent.name
            and all(channel.permissions_for(viewer).view_channel is True for viewer in viewers))


def _routes(cog):
    settings = cog.bot.get_cog('SquadCards').state['settings']
    routes = settings.get('routes', {}).copy()
    if 'category' in settings or 'destination' in settings:
        parent, dest = str(settings['category']), settings['destination']
        if routes.setdefault(parent, dest) != dest:
            return None
    if any(str(int(key)) != key or int(key) <= 0 or type(cid) is not int or cid <= 0
           for key, cid in routes.items()):
        return None
    return routes


def _section(channel):
    """A shared physical parent is never a game or directory-wide entry."""
    if reserved_channel(channel):
        game = central_chat(channel)
        return game.route_id if game else None
    return channel.category_id


def _section_game(channel):
    title = plain_channel_name(channel.category.name)
    return canonical_game(_SECTION_TITLES.get(title, title))


def directory_games(cog, interaction, member) -> tuple[str, ...]:
    """Use current game destinations, never infer a route from a display name."""
    from features.squad_chat_prompt import GAME_CHATS
    try:
        guild, user = interaction.guild, interaction.user
        if (guild.id != config.GUILD_ID or interaction.guild_id != guild.id
                or guild.unavailable is not False or not guild.default_role):
            return ()
        # authorize() fetches a separate same-ID Guild. Account for role changes
        # between submission, authorization and the latest cached member state.
        viewers = (user, member, guild.get_member(user.id))
        if not all(_viewer(guild, user.id, viewer) for viewer in viewers):
            return ()

        source = guild.get_channel(interaction.channel_id)
        if (not _visible(guild, source, viewers) or source.id != interaction.channel_id
                or not isinstance(interaction.channel, discord.TextChannel)
                or interaction.channel.guild is not guild or interaction.channel.id != source.id
                or interaction.channel.category_id != source.category_id):
            return ()

        routes = _routes(cog)
        if routes is None:
            return ()
        # A moved destination must not become a generic sibling in a different game.
        section = _section(source)
        if section is None or (source.id in GAME_CHATS and GAME_CHATS[source.id][0] != section):
            return ()
        if any(cid == source.id and key != str(section) for key, cid in routes.items()):
            return ()
        shared = source.id in config.COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS
        parents = [parent for parent, _, _ in GAME_CHATS.values()]
        if shared and (source.category_id in parents or str(source.category_id) in routes
                       or source.id in GAME_CHATS or source.id in routes.values()):
            return ()

        return _games(cog, guild, viewers, None if shared else source)
    except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, discord.DiscordException):
        return ()


def member_game_visible(cog, guild, member, game):
    try:
        if (guild.id != config.GUILD_ID or guild.unavailable is not False
                or member.guild is not guild or not _viewer(guild, member.id, member)):
            return False
        return game in _games(cog, guild, (member,), None)
    except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, discord.DiscordException):
        return False


def _games(cog, guild, viewers, source):
    from features.squad_chat_prompt import GAME_CHATS, configured_game
    parent_id = _section(source) if source is not None else None
    parents = [parent for parent, _, _ in GAME_CHATS.values()]
    games = set()
    for cid, (parent, _, label) in GAME_CHATS.items():
        if source is not None and parent_id != parent:
            continue
        if parents.count(parent) != 1 or cid in config.COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS:
            continue
        channel = guild.get_channel(cid)
        if (not _visible(guild, channel, viewers) or channel.id != cid
                or _section(channel) != parent or configured_game(cog, channel) != label):
            continue
        # The shared parent has no game title. If the caller is still in the
        # original section, retain its exact title check during the transition.
        game = canonical_game(label)
        original = channel if channel.category_id == parent else source
        if original is not None and original.category_id == parent and _section_game(original) != game:
            continue
        if game:
            games.add(game)
    return tuple(sorted(games))


def member_pair_visible(cog, guild, fresh, game):
    """Check both fresh role membership and cache against current game channels."""
    cached = guild.get_member(fresh.id)
    return (_viewer(guild, fresh.id, fresh) and _viewer(guild, fresh.id, cached)
            and game in _games(cog, guild, (fresh, cached), None))
