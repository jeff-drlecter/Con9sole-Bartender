"""Private club coin games, opened from the main menu."""
from __future__ import annotations

import asyncio

import discord

import config
from core.permissions import is_verified_member
from core.ui import SafeView
from features.daily_checkin import DICE_STAKE, CheckinStore, InsufficientCoins
from features.language_preferences import language


def can_play(inter: discord.Interaction) -> bool:
    member = inter.user
    return (inter.guild_id == config.GUILD_ID and is_verified_member(member)
            and member.guild.id == inter.guild_id and not member.bot and not member.pending
            and inter.permissions.view_channel and inter.permissions.use_application_commands)


async def deny(inter: discord.Interaction) -> None:
    await inter.response.send_message("請使用本人已驗證的會員帳戶，在可使用指令的社群頻道開啟選單。", ephemeral=True)


class GameNavigation(SafeView):
    @discord.ui.button(label="返回主選單", emoji="🍸", row=1)
    async def home(self, inter: discord.Interaction, button: discord.ui.Button):
        menu = inter.client.get_cog("Menu")
        if menu is None:
            await inter.response.send_message("主選單暫時無法開啟，請稍後使用 `/menu`。", ephemeral=True)
            return
        await menu.open_main_menu(inter)


class DiceView(GameNavigation):
    def __init__(self, store: CheckinStore, inter: discord.Interaction, balance: int):
        super().__init__(timeout=180)
        self.store = store
        self.owner_id = inter.user.id
        self.round_id = inter.id
        self.big.label = f"買大 · {DICE_STAKE} 幣"
        self.small.label = f"{'買細' if language(inter.user) == 'hk' else '買小'} · {DICE_STAKE} 幣"
        self.big.disabled = self.small.disabled = balance < DICE_STAKE

    @discord.ui.button(style=discord.ButtonStyle.primary, row=0)
    async def big(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "big")

    @discord.ui.button(style=discord.ButtonStyle.primary, row=0)
    async def small(self, inter: discord.Interaction, button: discord.ui.Button):
        await self.play(inter, "small")

    async def play(self, inter: discord.Interaction, side: str):
        if inter.user.id != self.owner_id or not can_play(inter):
            await deny(inter)
            return
        # Defer an update to the original private panel. Both buttons share its round ID.
        await inter.response.defer()
        try:
            result = await asyncio.to_thread(
                self.store.play_dice, inter.guild_id, self.owner_id, self.round_id, side)
        except InsufficientCoins:
            text = f"俱樂部幣不足 {DICE_STAKE}。你可以到每日簽到頻道使用 `/簽到` 領幣。"
        else:
            small = "細" if language(inter.user) == "hk" else "小"
            pick = "大" if result.side == "big" else small
            dice = " + ".join(str(value) for value in result.dice)
            outcome = "三骰相同" if len(set(result.dice)) == 1 else ("猜中" if result.delta > 0 else "未猜中")
            text = (f"🎲 你買了「{pick}」｜{dice} ＝ {sum(result.dice)}\n"
                    f"{outcome}，本局 {result.delta:+} 俱樂部幣。\n"
                    f"結算後餘額：{result.balance:,} 俱樂部幣")
        await inter.edit_original_response(content=text, view=GameNavigation(timeout=180),
                                           allowed_mentions=discord.AllowedMentions.none())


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
            f"{rules}\n按一下即下注 {DICE_STAKE} 幣。猜中淨賺 {DICE_STAKE} 幣，猜錯扣 {DICE_STAKE} 幣。")
    if balance < DICE_STAKE:
        text += "\n餘額不足。到每日簽到頻道使用 `/簽到` 即可領幣。"
    await inter.edit_original_response(content=text, view=DiceView(store, inter, balance),
                                       allowed_mentions=discord.AllowedMentions.none())
