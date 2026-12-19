"""Private, single-use consent for a self order. Gifts never use the wallet."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from time import monotonic

import discord

from core.ui import SafeView
from features.daily_checkin import local_day
from features.menu_actions import is_private_component
from features.drink_pricing import DRINK_PRICE, finish_drink, reserve_drink

log = logging.getLogger(__name__)
QUIET = discord.AllowedMentions.none()
FREE_RECEIPT = f"今日首杯免費。結果已送出，下一杯需 {DRINK_PRICE} 俱樂部幣，確認後才扣幣。"
PAID_RECEIPT = f"結果已送出，已扣 {DRINK_PRICE} 俱樂部幣。"


def now():
    return datetime.now(timezone.utc)


class SelfDrinkConfirm(SafeView):
    def __init__(self, cog, interaction, day):
        super().__init__(timeout=60)
        self.cog = cog
        self.origin = interaction
        self.day = day
        self.deadline = monotonic() + 60

    async def on_timeout(self):
        try:
            await self.origin.edit_original_response(
                content="確認已逾時，沒有扣幣。", view=None, allowed_mentions=QUIET
            )
        except discord.HTTPException:
            pass

    async def _take(self, interaction, *, confirm):
        source = self.origin
        if (self.is_finished() or not is_private_component(interaction)
                or interaction.user.id != source.user.id
                or interaction.guild_id != source.guild_id or interaction.channel_id != source.channel_id):
            await interaction.response.send_message("請本人重新點單。", ephemeral=True, allowed_mentions=QUIET)
            return False
        self.stop()  # claim before awaiting Discord, including concurrent cancel/confirm
        expired = monotonic() >= self.deadline or local_day(now()) != self.day
        proceed = confirm and not expired
        message = "已收到確認。扣幣及送出結果以私人回覆為準。" if proceed else "已取消，沒有扣幣。"
        if expired:
            message = "訂單已過期，沒有扣幣。請重新點單。"
        await interaction.response.edit_message(content=message, view=None, allowed_mentions=QUIET)
        return proceed

    @discord.ui.button(label=f"確認用 {DRINK_PRICE} 俱樂部幣", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction, button):
        if await self._take(interaction, confirm=True):
            await self.cog.do_drink(interaction, quote=self)

    @discord.ui.button(label="取消")
    async def cancel(self, interaction, button):
        await self._take(interaction, confirm=False)


class SelfOrder:
    """Keep the original request key across the quote and its button click."""
    def __init__(self, cog, interaction, quote):
        self.cog = cog
        self.interaction = interaction
        self.quote = quote
        self.store = getattr(cog.bot.get_cog("DailyCheckin"), "store", None)
        self.bot_id = cog.bot.user.id
        request = quote.origin.id if quote else interaction.id
        self.key = (self.store, interaction.guild_id, interaction.user.id, request)

    async def reserve(self):
        when = now()
        status = None
        if self.store is not None:
            task = asyncio.create_task(asyncio.to_thread(
                reserve_drink, *self.key, when, paid_day=self.quote.day if self.quote else None
            ))
            try:
                status = await asyncio.shield(task)
            except asyncio.CancelledError:
                # A worker may still be committing its reservation.
                if await task in ("free", "paid"):
                    await self.finish(False)
                raise
            except Exception:
                log.exception("Self-drink reservation failed for request %s", self.key[-1])
        # A busy wallet can keep an order waiting across local midnight.
        if status in ("free", "paid") and local_day(now()) != local_day(when):
            if not await self.finish(False):
                return False
            status = "expired"
        if status in ("free", "paid"):
            self.receipt = FREE_RECEIPT if status == "free" else PAID_RECEIPT
            return True
        view = None
        if status == "confirm":
            view = SelfDrinkConfirm(self.cog, self.interaction, local_day(when))
            message = (f"今日免費首杯已用。再點一杯需 **{DRINK_PRICE} 俱樂部幣**，飲品會在本頻道公開。"
                       "\n請在 60 秒內確認。每日 00:00（香港／台灣）重置。")
        else:
            message = {
                "insufficient": f"今日免費首杯已用，餘額不足 {DRINK_PRICE} 俱樂部幣。賜酒給朋友仍然免費。",
                "duplicate": "這張訂單已處理，請勿重複點單。",
                "busy": "上一杯還在處理中，請稍後再試。",
                "expired": "訂單已過期，請重新點單。",
            }.get(status, "暫時無法核對訂單，未有送出飲品。請稍後再試。")
        await self.interaction.edit_original_response(content=message, view=view, allowed_mentions=QUIET)
        return False

    async def finish(self, delivered):
        try:
            if await asyncio.to_thread(finish_drink, *self.key, now(), delivered=delivered, bot_id=self.bot_id):
                return True
        except Exception:
            log.exception("Self-drink settlement failed for request %s", self.key[-1])
        await self.interaction.edit_original_response(
            content="訂單結算待核對，請聯絡管理員，避免重複點單。", allowed_mentions=QUIET
        )
        return False
