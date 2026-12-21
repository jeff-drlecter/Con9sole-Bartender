"""Prepare a single Welcome follow-up. The caller owns the verification lock and receipt."""
from datetime import datetime

import aiohttp
import discord

import config
from cogs.member_entry import MemberEntryView
from features.welcome_verification import (
    CheckFailed, VERIFY_BUTTON, require_resolved_roles, safe_role, staff_member,
)


def _decimal(value):
    return isinstance(value, str) and value.isascii() and value.isdecimal()


def _complete_permissions(rows, *, roles):
    # SDK defaults (no overwrites, zero permissions/position) are not evidence.
    if not isinstance(rows, list):
        return False
    seen = set()
    for row in rows:
        identity = row.get('id')
        if not _decimal(identity) or int(identity) <= 0 or int(identity) in seen:
            return False
        seen.add(int(identity))
        if roles:
            if (not _decimal(row.get('permissions')) or type(row.get('position')) is not int
                    or row['position'] < 0 or type(row.get('managed')) is not bool
                    or not isinstance(row.get('name'), str) or not row['name'].strip()):
                return False
        elif (type(row.get('type')) is not int or row['type'] not in (0, 1)
              or not _decimal(row.get('allow')) or not _decimal(row.get('deny'))):
            return False
    return True


def _original_welcome(message, message_id, bot_id, joined_at, header, view):
    if (message.id != message_id or message.guild.id != config.GUILD_ID
            or message.channel.id != config.WELCOME_CHANNEL_ID
            or message.type is not discord.MessageType.default or message.webhook_id is not None
            or message.author.id != bot_id or not message.author.bot
            or message.content.partition('\n')[0] != header
            or not joined_at <= message.created_at <= discord.utils.utcnow()):
        return False

    # A reminder shares the Welcome header and verification button. Require the
    # entire original control set, each enabled and present exactly once.
    expected = {button.custom_id: button.style for button in view.children}
    for row in message.components:
        for button in row.children:
            if (not isinstance(button, discord.Button) or button.disabled
                    or expected.pop(button.custom_id, None) != button.style):
                return False
    return not expected


def _reminder_view(view):
    # Keep the exact callbacks also registered by MemberEntry.cog_load on restart.
    buttons = {button.custom_id: button for button in view.children}
    view.clear_items()
    for key in (VERIFY_BUTTON, 'entry:invite:v2', 'entry:help:v2'):
        button = buttons[key]
        button.row = 0
        view.add_item(button)
    # Serialize only. MemberEntry already handles all three IDs globally.
    view.stop()
    return view


async def prepare_reminder(
    bot, member_id: int, joined_at: datetime, message_id: int,
) -> tuple[discord.TextChannel, str, MemberEntryView] | None:
    """Resolve the original card and this exact membership afresh, without sending."""
    if (type(member_id) is not int or member_id <= 0 or type(message_id) is not int or message_id <= 0
            or not isinstance(joined_at, datetime) or joined_at.tzinfo is None):
        return None
    try:
        bot_id = bot.user.id
        state = bot._connection
        server = await state.http.get_guild(config.GUILD_ID, with_counts=False)
        if (not _complete_permissions(server.get('roles'), roles=True)
                or not isinstance(server.get('features'), list)):
            return None
        guild = discord.Guild(data=server, state=state)
        if (guild.id != config.GUILD_ID or guild.unavailable or not guild.owner_id or not guild.name
                or member_id in (guild.owner_id, bot_id)
                or 'MEMBER_VERIFICATION_GATE_ENABLED' not in guild.features):
            return None
        role = safe_role(guild)
        target = await state.http.get_channel(config.WELCOME_CHANNEL_ID)
        if (target.get('guild_id') != str(guild.id) or target.get('id') != str(config.WELCOME_CHANNEL_ID)
                or type(target.get('type')) is not int or target['type'] != discord.ChannelType.text.value
                or not _complete_permissions(target.get('permission_overwrites'), roles=False)):
            return None
        channel = discord.TextChannel(data=target, guild=guild, state=state)

        sender = await guild.fetch_member(bot_id)
        require_resolved_roles(sender)
        posting = channel.permissions_for(sender)
        if (sender.id != bot_id or not sender.bot or not sender.guild_permissions.manage_roles
                or role >= sender.top_role or not posting.view_channel
                or not posting.read_message_history or not posting.send_messages):
            return None

        original = await channel.fetch_message(message_id)
        header = f'🎉 歡迎 <@{member_id}> 加入 **{guild.name}**！'
        view = MemberEntryView(welcome=True)
        if not _original_welcome(original, message_id, bot_id, joined_at, header, view):
            return None

        # Fetch the newcomer last. discord.py defaults a missing pending flag to False.
        data = await guild._state.http.get_member(guild.id, member_id)
        if (type(data.get('pending')) is not bool or type(data.get('flags')) is not int
                or data['flags'] < 0 or not isinstance(data.get('roles'), list)):
            return None
        member = discord.Member(data=data, guild=guild, state=guild._state)
        require_resolved_roles(member)
        reading = channel.permissions_for(member)
        if (member.id != member_id or member.bot or member.system or member.joined_at != joined_at
                or member.is_timed_out() or member.flags.bypasses_verification or staff_member(member)
                or role in member.roles or member.top_role >= sender.top_role
                or not reading.view_channel or not reading.read_message_history):
            return None

        if member.pending:
            instructions = ('① 請先閱讀 Discord 入群守則，勾選同意後提交。\n'
                            '② 回到這裡，按下方綠色的「我是人類」完成驗證。')
        else:
            instructions = ('按下方綠色的「我是人類」就能完成驗證。\n'
                            '按鈕沒有反應？請等 10 秒再試，或按「聯絡 Helper」查看求助方式。')
        content = f'{header}\n{instructions}\n-# [打開歡迎卡]({original.jump_url})'
        return channel, content, _reminder_view(view)
    except (CheckFailed, discord.DiscordException, aiohttp.ClientError, OSError,
            AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
