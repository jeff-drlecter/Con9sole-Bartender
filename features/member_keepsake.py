"""Shared member card styling and anniversaries based on the current guild membership."""
import asyncio
import logging
import sqlite3
from calendar import monthrange
from datetime import date, datetime
from zoneinfo import ZoneInfo

import discord

import config
from core.card_navigation import MainMenuButton, MainMenuView
from core.ui import SafeView
from features.card_art import banner_file
from features.community_levels import CARD_STYLES, DEFAULT_CARD_STYLE, next_title
from features.collection_milestones import collection_size, display_title
from features.menu_actions import is_private_component

HONG_KONG = ZoneInfo("Asia/Hong_Kong")


def membership_years(joined_at, today: date):
    if not isinstance(joined_at, datetime) or joined_at.utcoffset() is None:
        return None
    joined = joined_at.astimezone(HONG_KONG).date()
    if today < joined:
        return None

    def anniversary_in(year):
        return date(year, joined.month, min(joined.day, monthrange(year, joined.month)[1]))

    this_year = anniversary_in(today.year)
    years = today.year - joined.year - (today < this_year)
    return years, this_year, anniversary_in(today.year + (today >= this_year))


def anniversary(joined_at, today: date):
    age = membership_years(joined_at, today)
    if age is None:
        return None
    years, this_year, next_day = age
    if years and today == this_year:
        return f"🎂 今天是你加入俱樂部 {years} 周年的日子！"
    milestone = f"已滿 {years} 周年" if years else "期待第一個周年"
    return f"{milestone} · 下次紀念日 {next_day:%d/%m/%Y}"


def anniversary_milestone(joined_at, today: date):
    """An actual current-membership anniversary, including leap-day joins."""
    age = membership_years(joined_at, today)
    return age[0] if age and age[0] and age[1] == today else None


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


def card_shell(member, style, permissions, *, title, description):
    embed = discord.Embed(title=title, description=description)
    avatar = getattr(member, "display_avatar", None)
    if isinstance(avatar, discord.Asset):
        embed.set_thumbnail(url=avatar.url)
    return embed, style_attachments(embed, style, permissions)


async def add_recognition(embed, guild_id, member_id):
    from features.recognition import counts
    if guild_id != config.GUILD_ID:
        return
    try:
        players, works = await asyncio.to_thread(counts, guild_id, member_id)
    except (sqlite3.Error, OSError):
        logging.getLogger(__name__).warning("Recognition totals unavailable")
        return
    embed.add_field(name="社群認同", value=f"❤️ 玩家讚好 **{players:,}** 人　💖 作品獲讚 **{works:,}** 次", inline=False)


async def shareable_card(cog, guild_id, member, permissions, *, showcase=False):
    """One public allowlist for share preview, message lookup and registration replies."""
    level = rank = selected = count = None
    style = DEFAULT_CARD_STYLE
    if cog is not None:
        try:
            level, rank, style = await asyncio.to_thread(cog.ledger.public_card, guild_id, member.id)
            selected = await asyncio.to_thread(display_title, guild_id, member.id)
            if showcase:
                count = await asyncio.to_thread(collection_size, guild_id, member.id)
        except (sqlite3.Error, OSError):
            logging.getLogger(__name__).warning("Optional public profile details unavailable")
    name = discord.utils.escape_markdown(discord.utils.escape_mentions(member.display_name))
    embed, files = card_shell(member, style, permissions, title="🎖️ Con9sole 會員卡", description=f"**{name}**")
    age = membership_years(getattr(member, "joined_at", None), datetime.now(HONG_KONG).date())
    await add_recognition(embed, guild_id, member.id)
    if showcase:
        from features.stream_center import card_stream
        # Only a same-guild interaction for a current member can show their opt-in link.
        if (getattr(permissions, 'guild_id', None) == guild_id
                and getattr(getattr(member, 'guild', None), 'id', None) == guild_id):
            card_stream(embed, getattr(permissions, 'client', None), guild_id, member.id)
        if level is not None:
            embed.description += f"\n**Lv.{level}** · {rank or '剛加入俱樂部'}"
        if selected:
            embed.add_field(name="🏅 展示稱號", value=discord.utils.escape_markdown(selected))
        if count:
            embed.add_field(name="🍾 酒吧收藏", value=f"已收藏 **{count:,}** 款酒")
        if age:
            years = f"加入俱樂部已滿 {age[0]} 年" if age[0] else "加入俱樂部未滿 1 年"
            embed.add_field(name="🎂 俱樂部足跡", value=years, inline=False)
        upcoming = next_title(level, rank) if level is not None else None
        if upcoming:
            embed.add_field(name="🌟 下一個稱號", value=f"Lv.{upcoming[0]} · {upcoming[1]}", inline=False)
        embed.set_footer(text="等級記錄參與的點滴，不代表遊戲實力。")
        return embed, files

    # Public Game Tag receipts retain their compact disclosure scope.
    lines = []
    if level is not None:
        lines.append(f"**Lv.{level}** · {rank or '剛加入俱樂部'}")
    if selected:
        lines.append("🏅 " + discord.utils.escape_markdown(selected))
    if age and age[0]:
        lines.append(f"🎂 加入俱樂部已滿 {age[0]} 年")
    if lines:
        embed.add_field(name="俱樂部足跡", value="\n".join(lines), inline=False)
    return embed, files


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
    embed, attachments = await shareable_card(cog, inter.guild_id, inter.user, inter, showcase=True)
    await inter.edit_original_response(content="可以截圖分享這張名片。", embed=embed, attachments=attachments,
                                       allowed_mentions=discord.AllowedMentions.none(),
                                       view=MainMenuView())
