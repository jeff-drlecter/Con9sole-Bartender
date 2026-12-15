"""Message Apps shortcuts. Looking at a card or planning never targets its author."""
import asyncio
from copy import copy
from dataclasses import dataclass
import sqlite3

import discord

from core.card_navigation import MainMenuButton
from core.permissions import is_verified_member
from core.private_source import SourceUnavailable, fresh_access
from core.ui import SafeView
from features.language_preferences import language
from features.member_keepsake import member_here, shareable_card
from features.menu_actions import is_private_component

NONE = discord.AllowedMentions.none()
UNAVAILABLE = "目前無法查看這則訊息或作者，請選擇社群內現有會員的訊息。"


async def deny(i):
    await i.response.send_message(UNAVAILABLE, ephemeral=True, allowed_mentions=NONE)


class CardActions(SafeView):
    """Register only new callbacks. The main menu already has its own persistent handler."""
    def __init__(self, *, timeout=None):
        super().__init__(timeout=timeout)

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


@dataclass(frozen=True)
class CardSource:
    guild: int
    channel: int
    message: int
    target: int

    @classmethod
    def capture(cls, i, message):
        if not same_channel(i, message) or message.webhook_id or message.author.bot:
            raise SourceUnavailable()
        return cls(i.guild_id, i.channel_id, message.id, message.author.id)

    def matches(self, i):
        return (member_here(i) and i.guild is not None and i.guild.id == i.guild_id == self.guild
                and i.channel_id == self.channel and i.permissions.read_message_history)


async def author(i, message, *, sending=False):
    _, member = await resolve_author(i, CardSource.capture(i, message), sending=sending)
    return member


async def resolve_author(i, source, *, sending=False):
    if not source.matches(i) or (sending and source.target == i.user.id):
        raise SourceUnavailable()
    viewer, channel = await fresh_access(i.guild, i.user.id, source.channel)
    if viewer.bot or viewer.id != i.user.id or viewer.guild.id != source.guild:
        raise SourceUnavailable()
    if sending:
        permission = "send_messages_in_threads" if isinstance(channel, discord.Thread) else "send_messages"
        if not getattr(channel.permissions_for(viewer), permission):
            raise SourceUnavailable()
    current = await channel.fetch_message(source.message)
    if (current.id != source.message or current.channel.id != source.channel or current.webhook_id
            or current.guild is None or current.guild.id != source.guild
            or current.author.bot or current.author.id != source.target):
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
    return viewer, member


def can_like(viewer, member):
    return (viewer.id != member.id and is_verified_member(viewer)
            and not viewer.bot and not member.bot and not viewer.system and not member.system)


class PlayerActions(CardActions):
    """Only this short-lived private view may change a like. Keep no message text."""
    def __init__(self, source, viewer, liked):
        super().__init__(timeout=14 * 60)
        self.source = source
        self.owner = viewer.id
        self.receipt_id = None
        self.desired = not liked
        if language(viewer) == "tw":
            self.like.label = "已按讚・取消" if liked else "給玩家按讚"
        else:
            self.like.label = "已讚好・取消" if liked else "讚好玩家"
        self.add_item(MainMenuButton())

    @discord.ui.button(emoji="❤️")
    async def like(self, i, button):
        if (self.is_finished() or not is_private_component(i) or i.user.id != self.owner
                or self.owner == self.source.target or not self.source.matches(i)
                or self.receipt_id is None or i.message.id != self.receipt_id):
            return await deny(i)
        self.stop()
        # A component update edits the original ephemeral card in place.
        await i.response.defer()
        try:
            viewer, member = await resolve_author(i, self.source)
            if not can_like(viewer, member):
                raise SourceUnavailable()
            from features.recognition import set_player_like
            await asyncio.to_thread(set_player_like, i.guild_id, viewer.id, member.id, self.desired)
        except (SourceUnavailable, discord.HTTPException, OSError, sqlite3.Error):
            return await i.edit_original_response(
                content="目前無法確認操作結果，請重新查看會員卡。", embed=None, attachments=[],
                view=CardActions.receipt(), allowed_mentions=NONE)
        await show_card(i, self.source, viewer, member)


async def add_friend_ids(embed, i, member):
    # Only explicit in-server lookups. Public receipts and screenshot cards stay compact.
    from features import game_ids
    if not member_here(i) or getattr(getattr(member, 'guild', None), 'id', None) != i.guild_id or member.bot:
        return
    try:
        rows = await asyncio.to_thread(game_ids.visible_ids, i.guild_id, member.id,
                                       game_ids.membership_key(member))
    except (OSError, sqlite3.Error):
        return
    lines = []
    for label, value, link in rows:
        line = f"{label}　`{value}`"
        if link:
            line += f" · [Steam 個人檔案]({link})"
        if sum(len(x) + 1 for x in lines) + len(line) > 950:
            embed.add_field(name="🎮 加好友", value="\n".join(lines), inline=False)
            lines = []
        lines.append(line)
    if lines:
        embed.add_field(name="🎮 加好友", value="\n".join(lines), inline=False)


async def show_card(i, source, viewer, member):
    view = content = None
    if can_like(viewer, member):
        from features.recognition import player_liked
        action = "按讚" if language(viewer) == "tw" else "讚好"
        try:
            liked = await asyncio.to_thread(player_liked, i.guild_id, viewer.id, member.id)
        except (OSError, sqlite3.Error):
            content = f"暫時無法讀取{action}狀態，請稍後重新查看會員卡。"
        else:
            view = PlayerActions(source, viewer, liked)
            content = f"只顯示{action}總數，不會通知對方。按鈕失效時，請從 Apps 重新查看會員卡。"
    levels = i.client.get_cog("CommunityLevels")
    embed, attachments = await shareable_card(levels, i.guild_id, member, i, showcase=True)
    await add_friend_ids(embed, i, member)
    receipt = await i.edit_original_response(content=content, embed=embed, attachments=attachments,
                                             view=view or CardActions.receipt(), allowed_mentions=NONE)
    if isinstance(view, PlayerActions):
        view.receipt_id = receipt.id


async def inspect_card(interaction: discord.Interaction, message: discord.Message):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        source = CardSource.capture(interaction, message)
        viewer, member = await resolve_author(interaction, source)
    except (SourceUnavailable, discord.HTTPException, OSError):
        return await interaction.edit_original_response(content=UNAVAILABLE, allowed_mentions=NONE)
    await show_card(interaction, source, viewer, member)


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
