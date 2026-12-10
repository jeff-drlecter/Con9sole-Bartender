"""Private Blackjack controls. Each action refers to one persisted hand and revision."""
from __future__ import annotations

import asyncio

import discord

from core.ui import SafeModal
from features.club_blackjack import BlackjackHand, BlackjackStore
from features.club_games_ui import FinishedGame, GameNavigation, can_play, deny, read_stake
from features.daily_checkin import CheckinStore, CoinBalanceOverflow, InsufficientCoins
from features.language_preferences import language
from features.club_table import deliver, illustrated_file, table_file
from features.club_spectators import notice, origin_channel, publish_blackjack


async def show_hand(inter: discord.Interaction, store: BlackjackStore, hand: BlackjackHand):
    dealer = " ".join(hand.dealer)
    if hand.dealer_hidden:
        dealer += " ＋ 暗牌"
    text = (f"🃏 **21 點 Blackjack**　注碼：{hand.stake:,} 俱樂部幣\n"
            f"莊家：{dealer}（{hand.dealer_total} 點{'可見' if hand.dealer_hidden else ''}）\n"
            f"你的手牌：{' '.join(hand.player)}（{hand.player_total} 點）")
    if hand.status == "open":
        text += f"\n可用餘額：{hand.balance:,} 幣。離開後可從「21 點」繼續本局。"
        view = PlayHand(store, inter.user.id, hand)
    else:
        if hand.player_natural or hand.dealer_natural:
            winner = "雙方" if hand.player_natural and hand.dealer_natural else ("你" if hand.player_natural else "莊家")
            text += f"\n{winner}起手 Blackjack。"
        outcome = {"win": "你贏了", "loss": "你輸了", "push": "和局，退回注碼"}[hand.status]
        text += f"\n{outcome}（本局 {hand.delta:+,} 幣）。結算後餘額：{hand.balance:,} 俱樂部幣。"
        view = FinishedGame(inter.user.id, "blackjack_entry")
    try:
        picture = await table_file(hand, getattr(inter, "app_permissions", None))
        await deliver(inter.edit_original_response, picture, edit=True, content=text, view=view,
                      allowed_mentions=discord.AllowedMentions.none())
    finally:
        await publish_blackjack(inter, store, hand.round_id)


class PlayHand(GameNavigation):
    def __init__(self, store: BlackjackStore, owner_id: int, hand: BlackjackHand):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = owner_id
        self.round_id = hand.round_id
        self.revision = hand.revision

    @discord.ui.button(label="要牌", style=discord.ButtonStyle.primary, row=0)
    async def hit(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "hit")

    @discord.ui.button(label="停牌", style=discord.ButtonStyle.secondary, row=0)
    async def stand(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "stand")

    @discord.ui.button(label="規則提示", emoji="💡", style=discord.ButtonStyle.secondary, row=0)
    async def rules(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        hk = language(inter.user) == "hk"
        text = ("「要牌」會多抽一張，「停牌」就到莊家。過咗 21 點就會輸。" if hk else
                "「要牌」會再抽一張，「停牌」則輪到莊家。超過 21 點即輸。")
        await inter.response.send_message(
            f"💡 **21 點規則**\n{text}\n"
            "A 自動計為 1 或 11 點，J、Q、K 各算 10 點。莊家點數後的 ＋ 代表還有一張暗牌。\n"
            "莊家未滿 17 點會要牌，達到 17 點即停牌。起手 Blackjack 同樣淨贏 1 倍注碼，和局退回注碼。",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def play(self, inter: discord.Interaction, action: str):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        await inter.response.defer()
        hand = await asyncio.to_thread(self.store.act, inter.guild_id, self.owner_id, self.round_id,
                                       self.revision, action)
        await show_hand(inter, self.store, hand)


class BlackjackStake(SafeModal, title="21 點 · 輸入注碼開局"):
    amount = discord.ui.TextInput(label="下注金額（俱樂部幣）", placeholder="例如 5", max_length=19)

    def __init__(self, store: BlackjackStore, owner_id: int, round_id: int, origin: int = 0):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = owner_id
        self.round_id = round_id
        self.origin = origin

    async def on_submit(self, inter: discord.Interaction):
        stake = await read_stake(inter, self.owner_id, self.amount.value)
        if stake is None:
            return
        await inter.response.defer()
        try:
            hand = await asyncio.to_thread(self.store.begin, inter.guild_id, self.owner_id, self.round_id, stake,
                                           origin_channel=self.origin if origin_channel(inter) == self.origin else 0)
        except InsufficientCoins:
            await inter.followup.send("注碼超出可用餘額，請重新填寫。", ephemeral=True)
            return
        except CoinBalanceOverflow:
            await inter.followup.send("派彩超出帳本上限，請降低注碼。", ephemeral=True)
            return
        await show_hand(inter, self.store, hand)


class BlackjackEntry(GameNavigation):
    def __init__(self, store: BlackjackStore, inter: discord.Interaction, balance: int):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = inter.user.id
        self.round_id = inter.id
        self.origin = origin_channel(inter)
        self.enter.disabled = balance < 1

    @discord.ui.button(label="填寫注碼開局", emoji="🃏", style=discord.ButtonStyle.primary, row=0)
    async def enter(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        await inter.response.send_modal(BlackjackStake(self.store, self.owner_id, self.round_id, self.origin))

    @discord.ui.button(label="牌桌示範", emoji="👀", style=discord.ButtonStyle.secondary, row=0)
    async def example(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        picture = await illustrated_file(getattr(inter, "app_permissions", None), ("10♥",), ("A♠", "6♦"), True, 10, 17)
        text = ("👀 **牌桌示範** · 不會開局或扣幣\n"
                "莊家：10♥ ＋ 暗牌，暫時只看到 10 點。\n"
                "玩家：A♠ 6♦ ＝ 17 點。這裡 A 算 11 點，再抽到 8 時，A 會改算 1 點，合共 15 點。")
        await deliver(inter.edit_original_response, picture, edit=True, content=text,
                      allowed_mentions=discord.AllowedMentions.none())


async def open_blackjack(inter: discord.Interaction, store: BlackjackStore, wallet: CheckinStore):
    if not can_play(inter):
        await deny(inter)
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    hand = await asyncio.to_thread(store.active, inter.guild_id, inter.user.id)
    if hand is not None:
        await show_hand(inter, store, hand)
        return
    balance = await asyncio.to_thread(wallet.balance, inter.guild_id, inter.user.id)
    hk = language(inter.user) == "hk"
    rules = ("撳「要牌」或「停牌」，鬥接近 21 點，爆 21 就輸。" if hk else
             "選擇「要牌」或「停牌」，比誰更接近 21 點，超過即輸。")
    text = (f"🃏 **21 點 Blackjack**　可用餘額：{balance:,} 俱樂部幣\n{rules}\n"
            "A 可當 1 或 11 點。莊家未到 17 點要牌，17 點起停牌（包括軟 17）。\n"
            "送出注碼即開局。所有勝局（包括起手 Blackjack）淨贏 1 倍注碼，和局退回注碼。")
    text += notice(origin_channel(inter))
    if balance < 1:
        text += "\n到每日簽到頻道使用 `/簽到` 即可領幣。"
    await inter.edit_original_response(content=text, view=BlackjackEntry(store, inter, balance),
                                       allowed_mentions=discord.AllowedMentions.none())
