"""Owner-bound private club coin adjustments using the existing server admin policy."""
from __future__ import annotations

import asyncio

import discord

import config
from core.permissions import is_server_admin
from core.private_source import SourceUnavailable, fresh_member
from core.ui import SafeModal, SafeView
from features.daily_checkin import (
    MAX_COIN_VALUE, AdjustmentConflict, CoinBalanceOverflow, InsufficientCoins, StaleCoinPreview,
)

DENIED = "只限本伺服器的管理員使用自己的調整表單。"


def owns_form(inter, owner):
    return (inter.guild is not None and inter.guild_id == inter.guild.id == config.GUILD_ID
            and inter.user.id == owner and not inter.user.bot and is_server_admin(inter.user))


async def current_target(inter, owner, target_id):
    if not owns_form(inter, owner):
        return None
    try:
        actor = await fresh_member(inter.guild, owner)
        if actor.id != owner or not is_server_admin(actor):
            return None
        member = await inter.guild.fetch_member(target_id)
    except (SourceUnavailable, discord.HTTPException, OSError):
        return None
    if member.id == target_id and member.guild.id == inter.guild_id and not member.bot:
        return member
    return None


def safe_text(value):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(value))


class AdjustmentForm(SafeModal, title="調整俱樂部幣"):
    def __init__(self, store, owner):
        super().__init__(timeout=300)
        self.store, self.owner = store, owner
        self.member = discord.ui.UserSelect(placeholder="搜尋會員", min_values=1, max_values=1)
        self.amount = discord.ui.TextInput(placeholder="例如 +10 或 -5", max_length=20)
        self.reason = discord.ui.TextInput(max_length=250, placeholder="例如：補發活動獎勵")
        for label, control in (("會員", self.member), ("加減金額（俱樂部幣）", self.amount), ("調整原因", self.reason)):
            self.add_item(discord.ui.Label(text=label, component=control))

    async def on_submit(self, inter):
        if not owns_form(inter, self.owner):
            await inter.response.send_message(DENIED, ephemeral=True)
            return
        raw = self.amount.value.strip()
        digits = raw[1:] if raw.startswith(("+", "-")) else raw
        reason = self.reason.value.strip()
        if (not digits.isascii() or not digits.isdecimal() or len(digits) > 19
                or not 0 < abs(int(raw)) <= MAX_COIN_VALUE or not reason or len(reason) > 250):
            await inter.response.send_message("請輸入非零整數及調整原因。", ephemeral=True)
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        values = self.member.values
        target = await current_target(inter, self.owner, values[0].id) if len(values) == 1 else None
        if target is None:
            await inter.edit_original_response(content="無法核實管理權限或所選會員，請重新開啟。")
            return
        delta = int(raw)
        try:
            before = await asyncio.to_thread(self.store.preview_adjustment, inter.guild_id, target.id, delta)
        except (CoinBalanceOverflow, InsufficientCoins):
            await inter.edit_original_response(content="金額超出可用餘額或帳本上限，請重新填寫。")
            return
        after = before + delta
        view = ConfirmAdjustment(self.store, self.owner, target.id, inter.id, delta, reason, inter.created_at, before)
        await inter.edit_original_response(
            content=(f"🪙 **調整預覽**\n會員：{safe_text(target.display_name)}（{target.id}）\n"
                     f"可用餘額：{before:,} → **{after:,}**（{delta:+,} 俱樂部幣）\n原因：{safe_text(reason)}"),
            view=view, allowed_mentions=discord.AllowedMentions.none())


class ConfirmAdjustment(SafeView):
    def __init__(self, store, owner, target, request_id, delta, reason, when, before):
        super().__init__(timeout=180)
        self.store, self.owner, self.target = store, owner, target
        self.request_id, self.delta, self.reason = request_id, delta, reason
        self.when, self.before = when, before

    @discord.ui.button(label="確認調整", style=discord.ButtonStyle.primary)
    async def confirm(self, inter, button):
        if not owns_form(inter, self.owner):
            await inter.response.send_message(DENIED, ephemeral=True)
            return
        await inter.response.defer()
        target = await current_target(inter, self.owner, self.target)
        if target is None:
            text = "無法核實目前的管理權限或會員資格，請重新開啟。"
        else:
            try:
                receipt = await asyncio.to_thread(self.store.adjust_coins, inter.guild_id, self.owner,
                                                  self.target, self.request_id, self.delta, self.reason,
                                                  self.when, self.before)
            except StaleCoinPreview:
                text = "會員餘額已變動，請重新開啟調整並核對金額。"
            except (CoinBalanceOverflow, InsufficientCoins):
                text = "金額超出可用餘額或帳本上限，請重新核對。"
            except AdjustmentConflict:
                text = "這筆調整已有不同的紀錄，請核對收據。"
            else:
                text = (f"✅ 已入帳｜{safe_text(target.display_name)}（{target.id}）\n"
                        f"{receipt.before:,} → {receipt.after:,}（{receipt.delta:+,} 俱樂部幣）\n"
                        f"操作者：{self.owner}｜收據：{self.request_id}")
        await inter.edit_original_response(content=text, view=None, allowed_mentions=discord.AllowedMentions.none())


async def open_adjustment(inter, store):
    if not owns_form(inter, inter.user.id):
        await inter.response.send_message(DENIED, ephemeral=True)
        return
    await inter.response.send_modal(AdjustmentForm(store, inter.user.id))
