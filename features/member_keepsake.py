"""Private member card styling and anniversaries based on the current guild membership."""
import asyncio
from calendar import monthrange
from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord

import config
from core.card_navigation import MainMenuButton, MainMenuView
from core.ui import SafeView
from features.card_art import banner_file
from features.community_levels import CARD_STYLES, level_for, rank_name
from features.menu_actions import is_private_component

HONG_KONG = ZoneInfo("Asia/Hong_Kong")


def anniversary(joined_at, today: date):
    if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None:
        return None
    joined = joined_at.astimezone(HONG_KONG).date()
    if today < joined:
        return None

    def anniversary_in(year):
        return date(year, joined.month, min(joined.day, monthrange(year, joined.month)[1]))

    this_year = anniversary_in(today.year)
    years = today.year - joined.year - (today < this_year)
    if years and today == this_year:
        return f"🎂 今天是你加入俱樂部 {years} 周年的日子！"
    next_day = anniversary_in(joined.year + years + 1)
    milestone = f"已滿 {years} 周年" if years else "期待第一個周年"
    return f"{milestone} · 下次紀念日 {next_day:%d/%m/%Y}"


def anniversary_milestone(joined_at, today: date):
    """An actual current-membership anniversary, including leap-day joins."""
    if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None:
        return None
    joined = joined_at.astimezone(HONG_KONG).date()
    years = today.year - joined.year
    day = min(joined.day, monthrange(today.year, joined.month)[1])
    return years if years > 0 and today == date(today.year, joined.month, day) else None


async def show_anniversary(inter):
    menu = MainMenuView()
    if not member_here(inter):
        await inter.response.send_message("請在俱樂部內查看入會紀念。", ephemeral=True)
        return
    joined = inter.user.joined_at
    today = datetime.now(HONG_KONG).date()
    message = anniversary(joined, today)
    if message:
        start = joined.astimezone(HONG_KONG).date()
        message = (f"🎂 **我的入會紀念**\n你在 {start:%d/%m/%Y} 加入俱樂部，"
                   f"這次入會至今已有 {(today - start).days} 天。\n{message}")
    years = anniversary_milestone(joined, today)
    if years:
        embed = discord.Embed(title=f"🎂 入會 {years} 周年紀念", description=message,
                              colour=CARD_STYLES["classic"][1])
        embed.set_footer(text="以這次加入俱樂部的日期計算 · 只供你查看")
        artwork = banner_file(embed, "classic", inter)
        await inter.response.send_message(embed=embed, files=[artwork] if artwork else [],
                                          view=menu, ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
        return
    await inter.response.send_message(message or "暫時無法取得這次入會的日期。",
                                      view=menu, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


def style_attachments(embed, style, inter):
    if style not in CARD_STYLES:
        style = "classic"
    label, colour = CARD_STYLES[style]
    embed.colour = colour
    if style != "classic":
        embed.set_author(name=label)
    artwork = banner_file(embed, style, inter)
    return [artwork] if artwork else []


def member_here(inter):
    return (inter.guild_id == config.GUILD_ID and isinstance(inter.user, discord.Member)
            and inter.user.guild.id == inter.guild_id and not inter.user.bot
            and inter.permissions.view_channel)


class StylePicker(discord.ui.Select):
    def __init__(self, current):
        super().__init__(placeholder="選擇會員卡風格", options=[
            discord.SelectOption(label=label, value=key, default=key == current)
            for key, (label, _) in CARD_STYLES.items()
        ])

    async def callback(self, inter):
        view = self.view
        await inter.response.defer()
        await asyncio.to_thread(view.cog.ledger.set_card_style, inter.guild_id, inter.user.id, self.values[0])
        card = await view.cog.member_card(inter)
        await inter.edit_original_response(content=None, **card, allowed_mentions=discord.AllowedMentions.none())


class StyleMenu(SafeView):
    def __init__(self, cog, owner, current):
        super().__init__(timeout=180)
        self.cog, self.owner = cog, owner
        self.add_item(StylePicker(current))
        self.add_item(MainMenuButton(row=1))

    @discord.ui.button(label="預覽分享名片", emoji="📸", row=1)
    async def share(self, inter, button):
        await share_preview(self.cog, inter)

    async def interaction_check(self, inter):
        if member_here(inter) and inter.user.id == self.owner and is_private_component(inter):
            return True
        await inter.response.send_message("請從自己的私人會員卡選擇風格。", ephemeral=True)
        return False


async def open_style(cog, inter):
    if not member_here(inter):
        await inter.response.send_message("請在俱樂部內開啟自己的會員卡。", ephemeral=True)
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    current = await asyncio.to_thread(cog.ledger.card_style, inter.guild_id, inter.user.id)
    await inter.edit_original_response(content="選擇風格可儲存並查看會員卡。想截圖分享，可以開啟精簡名片。",
                                       view=StyleMenu(cog, inter.user.id, current))


async def share_preview(cog, inter):
    if not member_here(inter):
        await inter.response.send_message("請在俱樂部內開啟自己的會員卡。", ephemeral=True)
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    profile, style = await asyncio.gather(
        asyncio.to_thread(cog.ledger.profile, inter.guild_id, inter.user.id),
        asyncio.to_thread(cog.ledger.card_style, inter.guild_id, inter.user.id))
    total = profile["total"]
    embed = discord.Embed(title="🎮 Con9sole 玩家名片",
                          description=discord.utils.escape_markdown(inter.user.display_name))
    attachments = style_attachments(embed, style, inter)
    embed.add_field(name="俱樂部足跡", value=f"Lv.{level_for(total)} · {rank_name(total) or '剛加入俱樂部'}")
    if isinstance(inter.user.display_avatar, discord.Asset):
        embed.set_thumbnail(url=inter.user.display_avatar.url)
    await inter.edit_original_response(content="可以截圖分享這張名片。", embed=embed, attachments=attachments,
                                       allowed_mentions=discord.AllowedMentions.none(),
                                       view=MainMenuView())
