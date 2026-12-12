"""Message Apps shortcuts. Looking at a card or planning never targets its author."""
from copy import copy

import discord

from core.card_navigation import MainMenuButton
from core.private_source import SourceUnavailable, fresh_access
from core.ui import SafeView
from features.member_keepsake import member_here, shareable_card
from features.menu_actions import is_private_component

NONE = discord.AllowedMentions.none()
UNAVAILABLE = "目前無法查看這則訊息或作者，請選擇社群內現有會員的訊息。"


async def deny(i):
    await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)


class CardActions(SafeView):
    """Register only new callbacks. The main menu already has its own persistent handler."""
    def __init__(self):
        super().__init__(timeout=None)

    @classmethod
    def receipt(cls):
        view = cls()
        view.add_item(MainMenuButton())
        view.stop()
        return view

    @discord.ui.button(label="我的會員卡", emoji="🎖️", custom_id="member:my-card:v1", style=discord.ButtonStyle.primary)
    async def mine(self, i, button):
        levels = i.client.get_cog("CommunityLevels")
        if not member_here(i) or levels is None:
            return await deny(i)
        await levels.menu_entry(i)

    @discord.ui.button(label="登記 ID", emoji="🎮", custom_id="member:my-ids:v1")
    async def register(self, i, button):
        if not member_here(i):
            return await deny(i)
        from features.game_id_ui import open_ids
        await open_ids(i)


def same_channel(i, message):
    return (member_here(i) and message.guild is not None and message.guild.id == i.guild_id
            and message.channel.id == i.channel_id and i.permissions.read_message_history)


async def author(i, message, *, sending=False):
    if (not same_channel(i, message) or message.webhook_id or message.author.bot
            or (sending and message.author.id == i.user.id)):
        raise SourceUnavailable()
    viewer, channel = await fresh_access(i.guild, i.user.id, i.channel_id)
    if sending:
        permission = "send_messages_in_threads" if isinstance(channel, discord.Thread) else "send_messages"
        if not getattr(channel.permissions_for(viewer), permission):
            raise SourceUnavailable()
    current = await channel.fetch_message(message.id)
    if (current.id != message.id or current.channel.id != i.channel_id or current.webhook_id
            or current.author.bot or current.author.id != message.author.id):
        raise SourceUnavailable()
    member = await i.guild.fetch_member(current.author.id)
    if member.bot or member.id != current.author.id or member.guild.id != i.guild_id:
        raise SourceUnavailable()
    if sending:
        # Reuse the viewer’s fresh channel/role snapshot. Recipients need visibility,
        # not posting rights. Private threads also require current membership.
        recipient = copy(member)
        recipient.guild = channel.guild
        if not channel.permissions_for(recipient).view_channel:
            raise SourceUnavailable()
        if isinstance(channel, discord.Thread) and channel.is_private():
            await channel.fetch_member(member.id)
    return member


async def inspect_card(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        member = await author(interaction, message)
    except (SourceUnavailable, discord.HTTPException, OSError):
        return await interaction.edit_original_response(content=UNAVAILABLE)
    levels = interaction.client.get_cog("CommunityLevels")
    embed, attachments = await shareable_card(levels, interaction.guild_id, member, interaction, showcase=True)
    await interaction.edit_original_response(embed=embed, attachments=attachments,
                                             view=CardActions.receipt(), allowed_mentions=NONE)


async def plan(interaction: discord.Interaction, message: discord.Message):
    plans = interaction.client.get_cog("SquadPlans")
    if not same_channel(interaction, message) or plans is None:
        return await deny(interaction)
    # No author, message text or link is copied into the plan.
    await plans.menu_entry(interaction)


async def social(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True, thinking=True)
    if message.author.id == interaction.user.id:
        return await interaction.edit_original_response(content="請選擇另一位會員的訊息。")
    try:
        target = await author(interaction, message, sending=True)
    except (SourceUnavailable, discord.HTTPException, OSError):
        return await interaction.edit_original_response(content=UNAVAILABLE)
    name = discord.utils.escape_markdown(discord.utils.escape_mentions(target.display_name))
    await interaction.edit_original_response(
        content=f"想為 **{name}**（{discord.utils.escape_markdown(target.name)}）做點什麼？\n"
                "選擇後會在本頻道公開發送，並提及對方。關閉此頁不會發送。",
        view=SocialChoice(interaction, message), allowed_mentions=NONE)


class SocialChoice(SafeView):
    def __init__(self, origin, message):
        super().__init__(timeout=120)
        self.origin = origin
        self.source = message

    @discord.ui.button(label="公開請喝一杯", emoji="🥂")
    async def drink(self, i, button):
        await self.deliver(i, "Drink")

    @discord.ui.button(label="公開加油", emoji="🙌")
    async def cheer(self, i, button):
        await self.deliver(i, "Cheers")

    async def deliver(self, i, name):
        if (self.is_finished() or i.user.id != self.origin.user.id or not is_private_component(i)
                or not same_channel(i, self.source)):
            return await deny(i)
        self.stop()
        await i.response.defer(ephemeral=True, thinking=True)
        cog = i.client.get_cog(name)
        try:
            await self.origin.edit_original_response(content="此操作已結束，請查看私人回覆。", view=None)
            if cog is None:
                raise SourceUnavailable()
            target = await author(i, self.source, sending=True)
        except (SourceUnavailable, discord.HTTPException, OSError):
            return await i.edit_original_response(content=UNAVAILABLE)
        # Existing cooldown, public-send policy, targeted mentions, XP and receipts.
        action = cog.do_drink if name == "Drink" else cog.do_cheers
        await action(i, to=target)
