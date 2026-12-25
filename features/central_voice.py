"""Game identity for shared voice categories. Never infer it from a room name."""
from __future__ import annotations

import discord

from features.central_layout import Game, layout_for
from features.hub_profiles import PROFILES
import utils
from utils import is_temp_vc_id


def requires_binding(channel) -> bool:
    """Keep an unmoved pair on the legacy path, but never fall back during a partial move."""
    if isinstance(channel, discord.Thread):
        channel = channel.parent
    guild = getattr(channel, 'guild', None)
    layout = layout_for(guild)
    if not layout:
        return False
    if layout.reserved(channel):
        return True
    # Match the endpoint first: an ID moved to another game's legacy category
    # must not inherit that category's still-valid pair.
    game = next((g for g in layout.games if channel.id in (g.chat_id, g.hub_id)), None)
    if not game:
        game = next((g for g in layout.games if channel.category_id == g.route_id), None)
    if not game:
        return False
    chat, hub = guild.get_channel(game.chat_id), guild.get_channel(game.hub_id)
    return not (channel.category_id == game.route_id and isinstance(chat, discord.TextChannel)
                and isinstance(hub, discord.VoiceChannel)
                and chat.category_id == hub.category_id == game.route_id)


def _owns_bot_role(me, target: discord.Role) -> bool:
    """A managed bot role must be uniquely bound to, and held by, this bot."""
    if not me or not me.bot:
        return False
    own = [r for r in me.roles if r.managed and r.tags and r.tags.bot_id == me.id]
    return own == [target]


def _own_hub_role(me, target: discord.Role, grant: discord.PermissionOverwrite) -> bool:
    if not _owns_bot_role(me, target):
        return False
    # Keep the hub's optional text grants. Do not copy them into created rooms.
    allowed = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
    for name in ('send_messages', 'read_message_history', 'send_messages_in_threads'):
        if getattr(grant, name) is True:
            setattr(allowed, name, True)
    return grant == allowed


# Existing, category-synced TFT hub. Compare raw masks, including bits the
# current SDK may not expose. A personal exception must never disappear.
_TFT_HUB = 1580883426431606895
_TFT_ROLE = 1580883274400665730
_BARTENDER_ROLE = 1417493340819292360


def _matches_tft_hub(channel, grants):
    guild = channel.guild
    bot_role = guild.get_role(_BARTENDER_ROLE)
    if not bot_role or bot_role not in grants or not _own_hub_role(guild.me, bot_role, grants[bot_role]):
        return False
    permissions = discord.Permissions(view_channel=True, connect=True, speak=True,
                                      send_messages=True, send_messages_in_threads=True,
                                      read_message_history=True).value
    expected = {
        guild.id: (0, discord.Permissions.view_channel.flag),
        _TFT_ROLE: (permissions, 0),
        _BARTENDER_ROLE: (permissions, 0),
    }
    return (len(channel._overwrites) == len(expected)
            and all(row.is_role() for row in channel._overwrites)
            and {row.id: (row.allow, row.deny) for row in channel._overwrites} == expected)


def _matches_profile(channel, game: Game) -> bool:
    """Check every original role and raw bit before accepting a legacy hub."""
    chat_id, role_id, expected = PROFILES[channel.id]
    if (game.chat_id, game.role_id) != (chat_id, role_id):
        return False
    guild = channel.guild
    rows = channel._overwrites
    if (len(rows) != len(expected)
            or not all(row.is_role() and isinstance(guild.get_role(row.id), discord.Role) for row in rows)
            or {row.id: (row.allow, row.deny) for row in rows} != expected):
        return False
    role = guild.get_role(role_id)
    # GTA explicitly shares new-room voice across its series like FC and NBA.
    # Its fixed hub and the creator's effective access remain unchanged.
    gta_series = (channel.id, chat_id, role_id) == (
        1460576823178956834, 1460576849741611116, 1460932913343496192)
    if not role or (not gta_series and not can_join(channel, role)):
        return False
    return (guild.id in expected and role_id in expected and _BARTENDER_ROLE in expected
            and _owns_bot_role(guild.me, guild.get_role(_BARTENDER_ROLE))
            and not role.is_default() and not role.managed
            and not role.permissions.administrator and not role.permissions.manage_channels
            and not role.permissions.manage_roles and not role.permissions.manage_guild)


def _voice_game(channel, *, hub: bool) -> Game | None:
    if not isinstance(channel, discord.VoiceChannel):
        return None
    guild = channel.guild
    layout = layout_for(guild)
    active = not hub
    if not layout or is_temp_vc_id(channel.id) != active:
        return None
    parent = layout.hub_category_id if hub else layout.active_category_id
    if (channel.category_id != parent or not isinstance(channel.category, discord.CategoryChannel)
            or channel.category.id != parent):
        return None
    if hub:
        game = next((g for g in layout.games if g.hub_id == channel.id), None)
        if not game:
            return None
        if channel.id in PROFILES:
            return game if _matches_profile(channel, game) else None
        # A simpler overwrite set at a different ID cannot stand in for a fixed hub.
        if any(game.chat_id == chat or game.role_id == role for chat, role, _ in PROFILES.values()):
            return None

    # The bot is the only permitted individual grant. A second connect grant,
    # even for a role outside the layout or an uncached target, is ambiguous.
    grants = channel.overwrites
    if len(grants) != len(channel._overwrites):
        return None  # Duplicate or unresolved targets must not disappear in a dict.
    if hub and channel.id == _TFT_HUB and not _matches_tft_hub(channel, grants):
        return None
    public = grants.get(guild.default_role)
    # Only hidden, fixed hubs may inherit Connect. Visible rooms must deny it.
    if (not public or public.view_channel is not active or public.connect is True
            or (active and public.connect is not False)):
        return None
    role = None
    for target, grant in grants.items():
        if target == guild.me:
            continue
        if target == guild.default_role:
            continue
        if hub and isinstance(target, discord.Role) and target.managed:
            if not _own_hub_role(guild.me, target, grant):
                return None
            continue
        # Only the reviewed version role can be reconstructed when creating
        # a room. Never silently drop a member or extra role restriction.
        if hub and (grant.connect is not True or grant.speak is not True):
            return None
        if grant.connect is True or (hub and grant.view_channel is True):
            if (role is not None or not isinstance(target, discord.Role) or grant.connect is not True
                    or grant.view_channel is not True or grant.speak is False):
                return None
            role = target
    if role is None:
        return None
    game = next((g for g in layout.games if g.role_id == role.id), None)
    if (not game or guild.get_role(game.role_id) != role or role.is_default() or role.managed
            or role.permissions.administrator or role.permissions.manage_channels):
        return None
    if hub:
        return game if channel.id == game.hub_id else None
    if hub_game(guild.get_channel(game.hub_id)) != game:
        return None
    if utils.TEMP_VC_CHATS.get(channel.id) != game.chat_id:
        return None
    if any(channel.id in (g.hub_id, g.chat_id) for g in layout.games):
        return None
    return game


def room_game(channel) -> Game | None:
    """Accept a fetched room too, provided any cached copy agrees with it."""
    game = _voice_game(channel, hub=False)
    if game:
        cached = channel.guild.get_channel(channel.id)
        if cached is not None and cached is not channel and _voice_game(cached, hub=False) != game:
            return None
    return game


def hub_game(channel) -> Game | None:
    return _voice_game(channel, hub=True)


def can_join(channel, member) -> bool:
    perms = channel.permissions_for(member)
    return perms.view_channel and perms.connect and perms.speak


def entry_game(source, member) -> Game | None:
    """Check both fixed endpoints, current access and explicit membership, even for admins."""
    guild = getattr(source, 'guild', None)
    layout = layout_for(guild)
    if not layout or not guild.me or not isinstance(member, discord.Member) or member.guild.id != guild.id:
        return None
    if member.bot or member.pending or member.is_timed_out():
        return None
    if isinstance(source, discord.TextChannel):
        game = layout.chat(source)
    else:
        game = hub_game(source)
    if not game or not any(role.id == game.role_id for role in member.roles):
        return None
    chat, hub = guild.get_channel(game.chat_id), guild.get_channel(game.hub_id)
    if (not isinstance(chat, discord.TextChannel) or chat.type != discord.ChannelType.text
            or layout.chat(chat) != game or not isinstance(chat.category, discord.CategoryChannel)
            or chat.category.id != layout.chat_category_id or not chat.permissions_for(member).view_channel
            or hub_game(hub) != game or not can_join(hub, member)
            or not isinstance(guild.get_channel(layout.active_category_id), discord.CategoryChannel)):
        return None
    from features.squad_game_chat import GAME_CHATS, central_chat
    if game.chat_id in GAME_CHATS and central_chat(chat) != game:
        return None
    return game


def creation_target(guild, game: Game):
    """Supply restrictions in the create call, never after briefly opening a public room."""
    layout = layout_for(guild)
    category = guild.get_channel(layout.active_category_id) if layout else None
    role = guild.get_role(game.role_id)
    if (not layout or game not in layout.games or not isinstance(category, discord.CategoryChannel)
            or hub_game(guild.get_channel(game.hub_id)) != game
            or not isinstance(role, discord.Role) or role == guild.default_role or not guild.me):
        raise ValueError('暫時無法核對遊戲語音房設定。')
    return category, {
        guild.default_role: discord.PermissionOverwrite(view_channel=True, connect=False),
        role: discord.PermissionOverwrite(view_channel=True, connect=True, speak=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, connect=True, manage_channels=True, move_members=True),
    }


def maintenance_pairs(interaction) -> str:
    """Private maintenance menu only. Verify cached pairs without creating rooms."""
    if (getattr(interaction, 'channel_id', None) != 1569717305489752216
            or getattr(interaction, 'type', None) != discord.InteractionType.application_command):
        return ''
    guild = interaction.guild
    layout = layout_for(guild)
    if not layout or guild.unavailable:
        return ''
    viewer = guild.get_member(interaction.user.id)
    if not viewer or not viewer.guild_permissions.administrator:
        return ''
    from features.squad_game_chat import central_chat
    moved = original = 0
    unknown = []
    for game in layout.games:
        hub = guild.get_channel(game.hub_id)
        chat = guild.get_channel(game.chat_id)
        if isinstance(hub, discord.VoiceChannel) and isinstance(chat, discord.TextChannel):
            if (central_chat(chat) == game and hub_game(hub) == game
                    and isinstance(guild.get_channel(layout.active_category_id), discord.CategoryChannel)):
                moved += 1
                continue
            if (hub.category_id == chat.category_id == game.route_id
                    and isinstance(hub.category, discord.CategoryChannel)
                    and hub.category.name == game.legacy_title
                    and game.hub_id in PROFILES and _matches_profile(hub, game)):
                original += 1
                continue
        unknown.append(game.label)
    result = f'固定入口配對及覆寫 · 集中 {moved} · 原區 {original} · 待核 {len(unknown)}'
    if unknown:
        result += '（' + '、'.join(unknown) + '）'
    return result
