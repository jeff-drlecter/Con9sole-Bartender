"""Private club coin games, opened from the main menu."""
from __future__ import annotations

import asyncio

import discord

from features.club_table import deliver, dice_file

import config
from core.card_navigation import MainMenuButton
from core.permissions import is_verified_member
from core.ui import SafeModal, SafeView
from features.daily_checkin import MAX_COIN_VALUE, TRIPLE_PAYOUT, CheckinStore, CoinBalanceOverflow, InsufficientCoins
from features.language_preferences import language
from features.club_spectators import notice, origin_channel, publish_dice


def can_play(inter: discord.Interaction) -> bool:
    member = inter.user
    return (inter.guild_id == config.GUILD_ID and is_verified_member(member)
            and member.guild.id == inter.guild_id and not member.bot and not member.pending
            and inter.permissions.view_channel and inter.permissions.use_application_commands)


async def deny(inter: discord.Interaction) -> None:
    await inter.response.send_message("請使用本人已驗證的會員帳戶，在可使用指令的社群頻道開啟選單。", ephemeral=True)


async def read_stake(inter: discord.Interaction, owner_id: int, value: str) -> int | None:
    if inter.user.id != owner_id or not can_play(inter):
        await deny(inter)
        return None
    raw = value.strip()
    if not (raw.isascii() and raw.isdecimal() and len(raw) <= 19 and int(raw) > 0):
        await inter.response.send_message("請輸入至少 1 幣的整數。", ephemeral=True)
        return None
    stake = int(raw)
    if stake > MAX_COIN_VALUE:
        await inter.response.send_message("注碼超出帳本上限，請重新填寫。", ephemeral=True)
        return None
    return stake


class GameNavigation(SafeView):
    def __init__(self, *, timeout):
        super().__init__(timeout=timeout)
        self.add_item(MainMenuButton(row=1))


class FinishedGame(GameNavigation):
    """Reopen the chosen game's private entry with a fresh interaction and stake."""
    def __init__(self, owner_id: int, entry_method: str):
        super().__init__(timeout=180)
        self.owner_id = owner_id
        self.entry_method = entry_method

    @discord.ui.button(label="再玩一局", emoji="🔁", style=discord.ButtonStyle.primary, row=0)
    async def again(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        entry = getattr(inter.client.get_cog("DailyCheckin"), self.entry_method, None)
        if entry is None:
            await inter.response.send_message("遊戲暫時未能開啟，請稍後再試。", ephemeral=True)
            return
        await entry(inter)


class StakeEntry(GameNavigation):
    def __init__(self, store: CheckinStore, inter: discord.Interaction, balance: int):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = inter.user.id
        self.round_id = inter.id
        self.origin = origin_channel(inter)
        self.enter.disabled = balance < 1

    @discord.ui.button(label="填寫注碼", style=discord.ButtonStyle.primary, row=0)
    async def enter(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        await inter.response.send_modal(StakeModal(self.store, self.owner_id, self.round_id, self.origin))

    @discord.ui.button(label="骰面示範", emoji="👀", row=0)
    async def example(self, inter: discord.Interaction, button: discord.ui.Button):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        await inter.response.defer(ephemeral=True, thinking=True)
        hk = language(inter.user) == "hk"
        text = ("👀 **骰面示範** · 固定例子，毋須使用俱樂部幣。\n"
                "3 + 4 + 5 ＝ 12 點，買「大」猜中。\n"
                "4 + 4 + 4 ＝ 12 點，但三粒一樣係「圍骰」，買大或買細都唔中。" if hk else
                "👀 **骰面示範** · 固定例子，無需使用俱樂部幣。\n"
                "3 + 4 + 5 ＝ 12 點，選「大」猜中。\n"
                "4 + 4 + 4 ＝ 12 點，但三顆相同屬於「圍骰」，選大或小都不會猜中。")
        picture = await dice_file(getattr(inter, "app_permissions", None), (4, 4, 4))
        await deliver(inter.edit_original_response, picture, edit=True, content=text,
                      view=GameNavigation(timeout=180), allowed_mentions=discord.AllowedMentions.none())


class StakeModal(SafeModal, title="填寫注碼"):
    amount = discord.ui.TextInput(label="下注金額（俱樂部幣）", placeholder="例如 5", max_length=19)

    def __init__(self, store: CheckinStore, owner_id: int, round_id: int, origin: int = 0):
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
        balance = await asyncio.to_thread(self.store.balance, inter.guild_id, self.owner_id)
        if stake > balance:
            await inter.followup.send(f"注碼超出餘額。現有 {balance:,} 俱樂部幣，請重新填寫。", ephemeral=True)
            return
        origin = self.origin if origin_channel(inter) == self.origin else 0
        await inter.edit_original_response(
            content=(f"本局注碼：**{stake:,} 俱樂部幣**。選擇下方玩法後即結算。\n"
                     f"猜中大小淨贏 {stake:,} 幣，猜中圍骰淨贏 {TRIPLE_PAYOUT * stake:,} 幣。猜錯扣 {stake:,} 幣。" + notice(origin)),
            view=DiceView(self.store, inter, self.round_id, stake, origin),
            allowed_mentions=discord.AllowedMentions.none())


class DiceView(GameNavigation):
    def __init__(self, store: CheckinStore, inter: discord.Interaction, round_id: int, stake: int, origin: int = 0):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = inter.user.id
        self.round_id = round_id
        self.stake = stake
        self.origin = origin
        self.big.label = "買大"
        self.small.label = "買細" if language(inter.user) == "hk" else "買小"

    @discord.ui.button(style=discord.ButtonStyle.primary, row=0)
    async def big(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "big")

    @discord.ui.button(style=discord.ButtonStyle.primary, row=0)
    async def small(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "small")

    @discord.ui.button(label="圍骰", style=discord.ButtonStyle.primary, row=0)
    async def triple(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "triple")

    async def play(self, inter: discord.Interaction, side: str):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        # Competing button presses share the round ID from the original private panel.
        await inter.response.defer()
        origin = self.origin if origin_channel(inter) == self.origin else 0
        result = None
        try:
            result = await asyncio.to_thread(
                self.store.play_dice, inter.guild_id, self.owner_id, self.round_id, side, self.stake,
                origin_channel=origin)
        except InsufficientCoins:
            text = f"俱樂部幣不足 {self.stake:,}。你可以到每日簽到頻道使用 `/簽到` 領幣。"
        except CoinBalanceOverflow:
            text = "這筆注碼的最高派彩超出帳本上限，請重新開局並降低注碼。"
        else:
            small = "細" if language(inter.user) == "hk" else "小"
            pick = {"big": "大", "small": small, "triple": "圍骰"}[result.side]
            dice = " + ".join(str(value) for value in result.dice)
            outcome = "猜中" if result.delta > 0 else "未猜中"
            text = (f"🎲 你買了「{pick}」{result.stake:,} 幣｜{dice} ＝ {sum(result.dice)}\n"
                    f"{outcome}，本局 {result.delta:+} 俱樂部幣。\n"
                    f"結算後餘額：{result.balance:,} 俱樂部幣")
        try:
            picture = await dice_file(getattr(inter, "app_permissions", None), result.dice if result else ())
            await deliver(inter.edit_original_response, picture, edit=True, content=text, view=FinishedGame(self.owner_id, "games_entry"),
                                               allowed_mentions=discord.AllowedMentions.none())
        finally:
            if result is not None:
                await publish_dice(inter, self.store, self.round_id, result)


async def open_games(inter: discord.Interaction, store: CheckinStore):
    if not can_play(inter):
        await deny(inter)
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    balance = await asyncio.to_thread(store.balance, inter.guild_id, inter.user.id)
    hk = language(inter.user) == "hk"
    rules = ("擲三粒骰，4–10 點係細，11–17 點係大。三粒一樣，買大買細都輸。" if hk else
             "擲三顆骰子，4–10 點為小，11–17 點為大。三顆相同時，押大或押小都輸。")
    title = "買大細" if hk else "猜大小"
    text = (f"🎲 **俱樂部遊戲 · {title}**\n俱樂部幣餘額：{balance:,} 俱樂部幣\n\n"
            f"{rules} 選「圍骰」時，任意三骰相同即淨贏注碼的 {TRIPLE_PAYOUT} 倍。\n先填寫注碼，再按玩法下注。")
    text += notice(origin_channel(inter))
    if balance < 1:
        text += "\n餘額不足。到每日簽到頻道使用 `/簽到` 即可領幣。"
    await inter.edit_original_response(content=text, view=StakeEntry(store, inter, balance),
                                       allowed_mentions=discord.AllowedMentions.none())
