"""One optional, bounded role assignment after a new Twitch approval commits."""
import asyncio
from copy import copy

import aiohttp
import discord

import config

STREAMER_ROLE_ID = 1377227369709961226
_EXPECTED = discord.Permissions(view_channel=True, connect=True, speak=True, stream=True)
MANUAL = "未能確認「主播」身份組，請手動核對及處理，無需重新審批。"


async def grant_streamer_role(guild, uid, bot_id):
    """Return private reviewer feedback. Never retry an ambiguous Discord write."""
    if guild.id != config.GUILD_ID or not bot_id or uid == bot_id:
        return MANUAL
    try:
        # Bound the time spent holding the roster lock. Use REST membership and
        # one fresh role map for both hierarchies without changing gateway state.
        async with asyncio.timeout(8):
            me = copy(await guild.fetch_member(bot_id))
            target = copy(await guild.fetch_member(uid))
            if (me.id != bot_id or me.bot is not True or me.guild.id != guild.id or
                    target.id != uid or target.bot is not False or target.guild.id != guild.id):
                return MANUAL
            snapshot = copy(guild)
            roles = await guild.fetch_roles()
            snapshot._roles = {r.id: r for r in roles if r.guild.id == guild.id}
            if (len(snapshot._roles) != len(roles) or guild.id not in snapshot._roles or
                    any(rid not in snapshot._roles for who in (me, target) for rid in who._roles)):
                return MANUAL
            me.guild = target.guild = snapshot
            role = snapshot.get_role(STREAMER_ROLE_ID)
            if (not role or role.id != STREAMER_ROLE_ID or role.name != "主播" or
                    role.managed is not False or role.permissions != _EXPECTED):
                return MANUAL
            if role in target.roles:
                return "申請人已有「主播」身份組。"
            if (not me.guild_permissions.manage_roles or me.top_role <= role or
                    uid == guild.owner_id or me.top_role <= target.top_role):
                return MANUAL
            await target.add_roles(role, reason="Twitch 直播主自薦已獲批准", atomic=True)
            return "已加入「主播」身份組。"
    except (discord.DiscordException, aiohttp.ClientError, OSError, RuntimeError,
            AttributeError, TypeError, ValueError, KeyError):
        return MANUAL
