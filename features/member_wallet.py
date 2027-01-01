"""Private wallet. The runtime has no AI issuer, spend path or provider."""
from __future__ import annotations

import asyncio
import os
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

import discord

import config
from core.permissions import is_verified_member
from core.ui import SafeView
from core.sqlite_storage import connect_sqlite
from features.daily_checkin import CheckinStore, HK
from features.language_preferences import language

PRICES = {"Terra": 1, "Sol": 2, "Astra": 8}


@dataclass(frozen=True)
class Points:
    available: int
    held: int
    capacity: int | None
    expires: date
    active: bool = False

    def __post_init__(self):
        if (any(type(n) is not int or n < 0 for n in (self.available, self.held))
                or (self.capacity is not None and
                    (type(self.capacity) is not int or not 8 <= self.capacity <= 28))
                or type(self.expires) is not date or type(self.active) is not bool):
            raise ValueError("invalid wallet snapshot")


@dataclass(frozen=True)
class PausedPoints:
    """Read-only point balances. No grants, settlement or automatic expiry of holds."""
    saved: int
    held: int
    expires: date | None


def paused_snapshot(store: CheckinStore, guild: int, user: int, when: datetime) -> PausedPoints:
    today = when.astimezone(HK).date()
    with connect_sqlite(store.path) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute("""SELECT saved, held, valid_through FROM wallet_ai_balances
                            WHERE guild=? AND user=?""", (guild, user)).fetchone()
    if row is None:
        return PausedPoints(0, 0, None)
    saved, held, stamp = row
    if any(type(n) is not int or n < 0 for n in (saved, held)):
        raise ValueError("invalid paused balance")
    expires = date.fromisoformat(stamp)
    return PausedPoints(saved if expires >= today else 0, held, expires)


class ReservationDeclined(Exception):
    """The ledger explicitly confirmed that this attempt made no reservation."""


class PointLedger(Protocol):
    """Offline injection boundary. The ledger must revalidate inside each transaction."""
    def checkin(self, guild: int, user: int, when: datetime) -> str: ...

    def read(self, guild: int, user: int, when: datetime) -> Points: ...

    def confirm(self, guild: int, user: int, when: datetime, request: int,
                model: str, expected: Points) -> Points: ...


@dataclass(frozen=True)
class Wallet:
    club: CheckinStore
    points: PointLedger | None = None


def member_wallet(store: CheckinStore) -> Wallet | None:
    """Only the wallet is shipped. Switching it off never drops balances."""
    if os.getenv("MEMBER_WALLET_ENABLED", "1") != "1":
        return None
    try:
        # Same backup and transaction policy as check-ins, independent accounting.
        with connect_sqlite(store.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS wallet_ai_balances (
                guild INTEGER NOT NULL, user INTEGER NOT NULL,
                saved INTEGER NOT NULL CHECK(saved >= 0),
                held INTEGER NOT NULL CHECK(held >= 0),
                valid_through TEXT NOT NULL, PRIMARY KEY(guild, user))""")
    except sqlite3.Error:
        # Optional UI failure must not prevent check-ins or games from loading.
        return None
    return Wallet(store)


def current(bot):
    lookup = getattr(getattr(bot, "cogs", None), "get", None)
    wallet = getattr(lookup("DailyCheckin"), "wallet", None) if callable(lookup) else None
    return wallet if isinstance(wallet, Wallet) else None


async def checkin_note(wallet, member, when, *, credited):
    """The public receipt and Club Coin transaction always stand on their own."""
    hk = language(member) == "hk"
    if wallet.points is None:
        return "AI 點暫未開放，唔會派點或扣點。" if hk else "AI 點暫未開放，不會派點或扣點。"
    if not credited:
        return ""
    try:
        state = await asyncio.wait_for(asyncio.to_thread(
            wallet.points.checkin, member.guild.id, member.id, when), timeout=2)
    except Exception:
        state = None
    lines = {
        "saved": "今日另得 1 AI 點。" if hk else "今天另獲 1 AI 點。",
        "full": "儲位已滿，今日冇加 AI 點。" if hk else "儲位已滿，今天未加 AI 點。",
        "empty": "今日派點額已用晒。" if hk else "今天的派點額已用完。",
        "booster": "已記錄本期簽到進度。",
        "rank": "今日等級額度上限不變。",
        "unconfirmed": "AI 點暫未開放。",
    }
    return lines.get(state if type(state) is str else None, "AI 點入帳結果待確認，請查看錢包。")


def _description(coins, points, hk, *, paused=None):
    amount = f"{coins:,}" if type(coins) is int else "暫未能核對"
    lines = [f"**俱樂部幣**　{amount}"]
    if paused is not None:
        lines.append("**AI 點**　暫未開放，唔派點亦唔扣點。" if hk else
                     "**AI 點**　暫未開放，暫停派點及扣點。")
        lines.append(f"結餘 {paused.saved}　可用 0　待結算 {paused.held}")
        lines.append(f"帳期截至 {paused.expires}（香港時間）" if paused.expires else "尚無到期日")
        if paused.held:
            lines.append("待結算點數保留至核對完成。")
    elif points is None:
        lines.append("**AI 點**　暫未能核對，已停止使用。")
    else:
        limit = f"　儲位 {points.capacity} 格" if points.capacity is not None else ""
        lines.extend([f"**AI 點**　可用 {points.available}　待結算 {points.held}{limit}",
                      f"有效至 {points.expires} 香港時間當日結束"])
        if points.held:
            lines.append("待結算點數暫時用唔到，只有普通儲點預留嘅部分會佔儲位。" if hk else
                         "待結算點數暫不可用，只有普通儲點預留的部分會佔儲位。")
        if not points.active:
            lines.append("AI 暫停使用，已記錄的點數保留至到期。")
    if points is not None and points.active:
        lines.append("每題預留　Terra 1 點 · Sol 2 點 · Astra 8 點")
    lines.append("兩種幣唔互換，遊戲輸贏唔影響 AI 點。" if hk else "兩種幣不能互換，遊戲輸贏不影響 AI 點。")
    return discord.Embed(title="我的錢包", description="\n".join(lines), color=0x237C73)


class WalletButton(discord.ui.Button):
    """No balances, model choice or member ID in the component identifier."""
    def __init__(self, wallet, owner, *, row, label="我的錢包", model=None, quote=None, decision=None):
        super().__init__(label=label, row=row, style=discord.ButtonStyle.secondary)
        self.wallet = wallet
        self.owner = owner
        self.model = model
        self.quote = quote
        self.decision = decision

    async def callback(self, inter):
        # Never edit a shared message. Each click creates its own private response.
        await inter.response.defer(ephemeral=True, thinking=True)

        async def finish(text=None, **kwargs):
            await inter.edit_original_response(content=text, allowed_mentions=discord.AllowedMentions.none(),
                                               **kwargs)

        guild = inter.guild
        expired = "此錢包入口已失效，請重新開啟會員中心。"
        if (guild is None or inter.guild_id != config.GUILD_ID or guild.id != inter.guild_id
                or inter.user.id != self.owner or current(inter.client) is not self.wallet
                or getattr(getattr(inter.message, "flags", None), "ephemeral", False) is not True
                or (self.view is not None and self.view.is_finished())):
            return await finish(expired)
        try:
            member = await asyncio.wait_for(guild.fetch_member(self.owner), 5)
            if (member.id != self.owner or member.guild.id != guild.id or member.bot or member.pending
                    or not is_verified_member(member) or not inter.channel.permissions_for(member).view_channel
                    or current(inter.client) is not self.wallet):
                return await finish(expired)
        except Exception:
            return await finish("暫時未能核實會員資格。")

        hk = language(member) == "hk"
        if self.decision is not None:
            if self.view is None or self.view.is_finished():
                return await finish(expired)
            # Consume both buttons before any further await. The ledger also deduplicates.
            self.view.stop()
            if self.decision == "cancel":
                return await finish("已取消，冇扣點。" if hk else "已取消，沒有扣點。")

        backend = self.wallet.points
        context = (guild.id, self.owner, inter.created_at)
        points = paused = None
        if backend is None:
            try:
                paused = await asyncio.wait_for(asyncio.to_thread(
                    paused_snapshot, self.wallet.club, *context), 3)
            except Exception:
                pass
        else:
            try:
                candidate = await asyncio.wait_for(asyncio.to_thread(backend.read, *context), 3)
                if isinstance(candidate, Points) and candidate.expires >= inter.created_at.astimezone(HK).date():
                    points = candidate
            except Exception:
                pass
        if current(inter.client) is not self.wallet:
            return await finish(expired)
        usable = points is not None and points.active and not points.held
        if self.model is not None:
            if not usable or self.model not in PRICES:
                return await finish("AI 暫停或有待結算項目，未新增扣點。")
            cost = PRICES[self.model]
            if points.available < cost:
                return await finish(f"{self.model} 尚差 {cost - points.available} 點，未扣點。")
            if self.decision == "confirm":
                if points != self.quote:
                    return await finish("額度已變更，請重新選擇。")
                try:
                    updated = await asyncio.wait_for(asyncio.to_thread(
                        backend.confirm, *context, inter.id, self.model, self.quote), 3)
                    if not isinstance(updated, Points) or updated.held:
                        raise ValueError("unsettled")
                except ReservationDeclined:
                    return await finish("額度或資格已變更，今次冇扣點，請重新選擇。" if hk else
                                        "額度或資格已變更，本次未扣點，請重新選擇。")
                except Exception:
                    return await finish("結果待確認，請先查看錢包，勿重複提交。")
                return await finish(f"模擬完成 · {self.model} · 剩餘 {updated.available} AI 點。")
            review = SafeView(timeout=90)
            for decision, label in (("confirm", "確認模擬"), ("cancel", "取消")):
                review.add_item(WalletButton(self.wallet, self.owner, row=0, label=label,
                                             model=self.model, quote=points, decision=decision))
            return await finish(f"模擬 · {self.model} 將預留 {cost} 點。可用 {points.available} 點，"
                                f"預留後餘 {points.available - cost} 點。只使用合成資料，不會外傳。",
                                view=review)
        try:
            coins = await asyncio.wait_for(asyncio.to_thread(
                self.wallet.club.balance, guild.id, self.owner), 3)
        except Exception:
            coins = None
        if current(inter.client) is not self.wallet:
            return await finish(expired)
        panel = SafeView(timeout=120) if usable else None
        if panel:
            for model, cost in PRICES.items():
                label = f"{model} · {cost} 點"
                if points.available < cost:
                    label += f"（差 {cost - points.available} 點）"
                panel.add_item(WalletButton(self.wallet, self.owner, row=0, label=label, model=model))
        return await finish(embed=_description(coins, points, hk, paused=paused),
                            view=panel)
