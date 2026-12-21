from __future__ import annotations

import logging
from typing import Union

import discord
from discord import app_commands
from discord.ext import commands

import config
from features import staff_welcome_ui
from features.welcome_reminders import WelcomeReminders
from features.card_art import banner_file

log = logging.getLogger("con9sole-bartender.welcome")


def welcome_message(member, rules_mention: str, bot_mention: str) -> str:
    """Keep the verification source line intact and give newcomers one first step."""
    return "\n".join((
        f"🎉 歡迎 {member.mention} 加入 **{member.guild.name}**！",
        f"✅ 同意 {rules_mention} 後，按 **「我是人類」** 解鎖完整功能。",
        "🎮 找隊友按「今晚玩什麼？」或「認識助手」。",
        "-# 按鈕沒反應？10 秒後再試，或按「聯絡 Helper」。",
    ))


async def _send_welcome(channel: discord.TextChannel, message: str, view: discord.ui.View):
    # Keep the original content intact for self-service and staff verification.
    options = dict(view=view, allowed_mentions=discord.AllowedMentions.none())
    me = getattr(channel.guild, 'me', None)
    permissions = channel.permissions_for(me) if me else discord.Permissions.none()
    embed = discord.Embed()
    picture = banner_file(embed, "welcome", permissions) if permissions.embed_links else None
    if picture:
        try:
            return await channel.send(message, embed=embed, file=picture, **options)
        except discord.HTTPException as exc:
            # Only retry a rejected upload. A timeout may already have delivered the card.
            if exc.status != 413 and exc.code not in (40005, 50013):
                raise
    return await channel.send(message, **options)


async def mention_or_id(
    guild: discord.Guild,
    user_or_id: Union[int, discord.abc.User, discord.Member, None],
) -> str:
    if user_or_id is None:
        return "（未知成員）"
    if isinstance(user_or_id, discord.Member):
        return user_or_id.mention
    if isinstance(user_or_id, discord.User):
        uid = user_or_id.id
    elif isinstance(user_or_id, int):
        uid = user_or_id
    else:
        return f"User ID: {getattr(user_or_id, 'id', '未知')}"

    member = guild.get_member(uid)
    if member is None:
        try:
            member = await guild.fetch_member(uid)
        except (discord.NotFound, discord.HTTPException):
            member = None
    return member.mention if member else f"User ID: {uid}"


class WelcomeLog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.reminders = WelcomeReminders(bot)
        self.verify_newcomer = app_commands.ContextMenu(
            name=staff_welcome_ui.COMMAND, callback=staff_welcome_ui.preview,
        )
        # Helpers receive access via the guild's override for this command.
        self.verify_newcomer.default_permissions = discord.Permissions(manage_guild=True)

    async def cog_load(self):
        self.bot.tree.add_command(self.verify_newcomer, guild=discord.Object(id=config.GUILD_ID))
        self.reminders.start()

    async def cog_unload(self):
        await self.reminders.stop()
        self.bot.tree.remove_command(self.verify_newcomer.name, guild=discord.Object(id=config.GUILD_ID),
                                     type=self.verify_newcomer.type)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        try:
            if member.bot or member.guild.id != config.GUILD_ID:
                return
            channel = member.guild.get_channel(config.WELCOME_CHANNEL_ID)
            if isinstance(channel, discord.TextChannel):
                rules_channel = member.guild.get_channel(config.RULES_CHANNEL_ID)
                rules_mention = (
                    rules_channel.mention
                    if isinstance(rules_channel, discord.TextChannel)
                    else f"<#{config.RULES_CHANNEL_ID}>"
                )
                bot_mention = self.bot.user.mention if self.bot.user else "@Con9sole-Bartender"

                # Fetch current onboarding roles; the join payload can precede role updates.
                try:
                    preference_member = await member.guild.fetch_member(member.id)
                except discord.NotFound:
                    return
                except discord.HTTPException:
                    preference_member = member
                message = welcome_message(preference_member, rules_mention, bot_mention)
                from cogs.member_entry import MemberEntryView
                sent = await _send_welcome(channel, message, MemberEntryView(welcome=True))
                if preference_member.id == member.id and preference_member.joined_at == member.joined_at:
                    try:
                        await self.reminders.schedule(member, sent)
                    except Exception:
                        log.warning('Welcome delivered but reminder could not be scheduled')
        except Exception as exc:
            log.exception("Failed to send welcome message: member=%s guild=%s", member.id, member.guild.id)



async def setup(bot: commands.Bot):
    await bot.add_cog(WelcomeLog(bot))
