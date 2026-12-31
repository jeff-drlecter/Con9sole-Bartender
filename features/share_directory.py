"""Limit a shared FC directory to the viewer's own active, visible clubs."""

import discord

import config
from core.audit_monitor import ALERT_CHANNEL
from core.permissions import is_server_admin
from core.private_source import SourceUnavailable
from features import community_scope
from features.community_directory import DirectoryError

FC = 'EA SPORTS FC'


def _visible(cog, i, member):
    from features.share_access import viewer

    if member.id != i.user.id or not viewer(i, 'fc'):
        return False
    if i.channel_id not in (config.PUBLIC_CHAT_CHANNEL_ID, ALERT_CHANNEL):
        return FC in community_scope.directory_games(cog, i, member)
    # These are read-only bridges. Never present them as an FC interaction
    # to the application, assignment or management flows.
    if i.channel_id == ALERT_CHANNEL and not is_server_admin(member):
        return False
    channel = i.guild.get_channel(i.channel_id)
    return (channel is not None and channel.permissions_for(member).view_channel is True
            and community_scope.member_game_visible(cog, i.guild, i.user, FC)
            and community_scope.member_pair_visible(cog, i.guild, member, FC))


async def require_fc(cog, interaction, member):
    """Recheck the real source and destination after every authorization."""
    from features.share_access import require_read

    try:
        await require_read(interaction, member, 'fc')
        if _visible(cog, interaction, member):
            return
    except (SourceUnavailable, OSError, AttributeError, LookupError, TypeError, ValueError,
            RuntimeError, discord.DiscordException):
        pass
    raise DirectoryError('請確認你可查看 FC 聊天組隊，再從分享卡開啟公會目錄。')
