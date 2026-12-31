"""Manual daily check-in: private validation, one silent public coin receipt."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import unicodedata

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

import config
from core.permissions import is_verified_member
from core.storage_paths import DATA_DIR
from core.ui import SafeView
from features.club_blackjack import BlackjackStore
from features.daily_checkin import COINS, CheckinStore
from features.language_preferences import language
from features.member_wallet import Wallet, WalletButton, checkin_note
from features.drink_views import FeatureButton

log = logging.getLogger(__name__)


def safe_name(name: str) -> str:
    # Names remain readable without injecting new lines, mentions or markdown.
    name = "".join(c for c in str(name) if not unicodedata.category(c).startswith("C"))
    name = " ".join(name.split())[:80] or "會員"
    return discord.utils.escape_markdown(discord.utils.escape_mentions(name))


PRIVATE = {
    "channel": ("請喺每日簽到頻道 {channel} 使用。", "請在每日簽到頻道 {channel} 使用。"),
    "verified": ("請先喺新人入口按「我是人類」完成會員驗證同入服審查，再簽到。", "請先在新人入口按「我是人類」完成會員驗證及入服審查，再簽到。"),
    "unavailable": ("暫時未能核實或記錄簽到，請稍後再試。", "暫時未能核實或記錄簽到，請稍後再試。"),
    "duplicate": ("今日已簽到，唔會重複派俱樂部幣或發收據。", "今天已簽到，不會重複派俱樂部幣或發收據。"),
    "uncertain": ("今日簽到同 10 俱樂部幣已記錄；公開收據未能確認，唔會自動重發。", "今天簽到及 10 俱樂部幣已記錄；公開收據未能確認，不會自動重發。"),
    "done": ("簽到完成，10 俱樂部幣已入帳。", "簽到完成，10 俱樂部幣已入帳。"),
}


def private_text(member, key: str) -> str:
    hk, neutral = PRIVATE[key]
    return hk if language(member) == "hk" else neutral


def games_button(*, row=0):
    return FeatureButton(label="玩俱樂部遊戲", emoji="🎲", cog="Menu",
                         method="open_entertainment_menu", row=row,
                         custom_id="bartender:checkin:play_games")


class CheckinGamesView(SafeView):
    """Stateless public receipt button; always routes for the clicking member."""
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(games_button())

    @classmethod
    def receipt(cls):
        # Serialize buttons without retaining a dispatch entry per message.
        # The matching global view registered in cog_load handles every click.
        view = cls()
        view.stop()
        return view


class DailyCheckin(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.store = CheckinStore(DATA_DIR / "daily_checkin.sqlite3")
        self.blackjack = BlackjackStore(self.store)
        self._games_view = None
        self.wallet: Wallet | None = None  # Disabled until explicitly wired.

    async def cog_load(self):
        if self._games_view is None:
            self._games_view = CheckinGamesView()
            self.bot.add_view(self._games_view)

    async def cog_unload(self):
        if self._games_view is not None:
            self._games_view.stop()
            self._games_view = None

    async def admin_coins_entry(self, inter: discord.Interaction):
        from features.admin_coin_ui import open_adjustment
        await open_adjustment(inter, self.store)

    async def bar_order_entry(self, inter: discord.Interaction):
        from features.bar_order_ui import open_challenge
        await open_challenge(inter, self.store.path)

    async def blackjack_entry(self, inter: discord.Interaction):
        from features.club_blackjack_ui import open_blackjack
        await open_blackjack(inter, self.blackjack, self.store)

    async def duels_entry(self, inter: discord.Interaction):
        from features.club_duel_ui import open_duels
        await open_duels(inter, self.store)

    async def games_entry(self, inter: discord.Interaction):
        from features.club_games_ui import open_games
        await open_games(inter, self.store)

    @app_commands.command(name="簽到", description="每日簽到，領取一次 10 俱樂部幣")
    @app_commands.guilds(discord.Object(id=config.GUILD_ID))
    async def checkin(self, inter: discord.Interaction):
        # A public defer would expose validation failures. The public receipt uses
        # TextChannel.send: Discord forces the first followup after a private defer
        # to stay private even if ephemeral=False is requested.
        await inter.response.defer(ephemeral=True, thinking=True)

        async def finish(key, *, credited=False):
            text = private_text(inter.user, key)
            card = {}
            if key == "channel":
                text = text.format(channel=f"<#{target}>" if target else "（尚未設定）")
            if key in ("done", "duplicate", "uncertain"):
                try:
                    levels = self.bot.get_cog("CommunityLevels")
                    if levels is not None:
                        card = await asyncio.wait_for(levels.member_card(inter), timeout=5)
                except Exception:
                    # Optional display must not turn a saved credit into a failure,
                    # nor retry the public send after it may already have arrived.
                    log.exception("Daily check-in member card unavailable")
                if not card:
                    try:
                        balance = await asyncio.to_thread(self.store.balance, guild.id, inter.user.id)
                        text += f"\n俱樂部幣餘額：{balance:,} 俱樂部幣。"
                    except Exception:
                        log.exception("Club coin balance unavailable")
                # Enrich this check-in's freshly built card only. Generic member
                # cards and their existing navigation remain unchanged.
                wallet = getattr(self, "wallet", None)
                if card.get("view") is not None:
                    card["view"].add_item(games_button(row=3))
                elif isinstance(wallet, Wallet):
                    card["view"] = SafeView(timeout=180)
                    card["view"].add_item(games_button())
                else:
                    card["view"] = CheckinGamesView.receipt()
                if isinstance(wallet, Wallet):
                    note = await checkin_note(wallet, member, when, credited=credited)
                    if note:
                        text += "\n" + note
                    card["view"].add_item(WalletButton(wallet, member.id, row=3))
            await inter.edit_original_response(content=text, **card,
                                               allowed_mentions=discord.AllowedMentions.none())

        target = getattr(config, "DAILY_CHECKIN_CHANNEL_ID", None)
        channel, guild = inter.channel, inter.guild
        if (not target or inter.guild_id != config.GUILD_ID or guild is None
                or guild.id != config.GUILD_ID or inter.channel_id != target
                or not isinstance(channel, discord.TextChannel)
                or channel.id != target or channel.guild.id != config.GUILD_ID):
            await finish("channel")
            return
        try:
            member = await asyncio.wait_for(guild.fetch_member(inter.user.id), timeout=5)
            if (not is_verified_member(member) or member.id != inter.user.id
                    or member.guild.id != guild.id or member.bot or member.pending):
                await finish("verified")
                return
            member_permissions = channel.permissions_for(member)
            if not member_permissions.view_channel or not member_permissions.use_application_commands:
                await finish("unavailable")
                return
            if guild.me is None:
                await finish("unavailable")
                return
            permissions = channel.permissions_for(guild.me)
            if not permissions.view_channel or not permissions.send_messages:
                await finish("unavailable")
                return
            when = inter.created_at  # Stable invocation day, including a midnight retry.
            fresh = await asyncio.to_thread(self.store.claim, guild.id, member.id, inter.id, when)
            if not fresh:
                prior = await asyncio.to_thread(self.store.receipt, guild.id, member.id, when)
                await finish("duplicate" if prior and prior[1] else "uncertain")
                return
        except (discord.HTTPException, aiohttp.ClientError, OSError, sqlite3.Error, ValueError):
            log.exception("Daily check-in validation/storage unavailable")
            await finish("unavailable")
            return

        try:
            receipt = await asyncio.wait_for(channel.send(
                f"✅ {safe_name(member.display_name)} 完成今日簽到，獲得 {COINS} 俱樂部幣。",
                silent=True, allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=True, nonce=inter.id, view=CheckinGamesView.receipt()), timeout=15)
            await asyncio.to_thread(self.store.delivered, guild.id, member.id, when, receipt.id)
        except (discord.HTTPException, aiohttp.ClientError, OSError, sqlite3.Error):
            log.exception("Daily check-in credit saved; receipt delivery unconfirmed")
            await finish("uncertain", credited=True)
            return
        await finish("done", credited=True)


async def setup(bot):
    await bot.add_cog(DailyCheckin(bot))
