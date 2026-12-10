"""A private fixed-deck lesson. It has no wallet, round ID or public delivery path."""
import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeView
from features.club_blackjack import hand_total
from features.club_games_ui import can_play, deny
from features.club_table import deliver, illustrated_file
from features.language_preferences import language

PLAYER = ("A♠", "6♦", "8♣", "6♥")
DEALER = ("10♥", "7♣")


class TableLesson(SafeView):
    def __init__(self, owner, cards=2, finished=False):
        super().__init__(timeout=180)
        self.owner, self.cards, self.finished = owner, cards, finished
        self.transitioning = False
        if finished:
            self.remove_item(self.hit)
            self.remove_item(self.stand)
        else:
            self.remove_item(self.again)
        self.add_item(MainMenuButton(row=1))

    async def show(self, interaction):
        player = PLAYER[:self.cards]
        dealer = DEALER if self.finished else DEALER[:1]
        score, soft = hand_total(player)
        house, _ = hand_total(dealer)
        hk = language(interaction.user) == "hk"
        lines = ["👀 **牌桌示範** · 固定牌序，不會開局或扣幣",
                 f"莊家：{' '.join(dealer)}{' ＋ 暗牌' if not self.finished else ''}（{house} 點{'可見' if not self.finished else ''}）",
                 f"玩家：{' '.join(player)}（{score} 點）"]
        if self.finished:
            outcome = "和局" if score == house else ("玩家勝出" if score > house else "莊家勝出")
            lines.append(f"**{outcome}** · 莊家在 {house} 點停牌。本次練習沒有收支。")
        elif soft:
            lines.append("A 而家當 11 點。試吓要牌，睇吓抽到 8 會點計。" if hk else
                         "A 目前算 11 點。試著要牌，看看抽到 8 時點數會如何改變。")
        else:
            lines.append("抽到 8，A 自動當 1 點，所以係 15 點。可以再要牌或者停牌。" if hk else
                         "抽到 8，A 自動改算 1 點，因此是 15 點。可以再次要牌或停牌。")
        picture = await illustrated_file(getattr(interaction, "app_permissions", None),
                                         dealer, player, not self.finished, house, score)
        await deliver(interaction.edit_original_response, picture, edit=True,
                      content="\n".join(lines), view=self, allowed_mentions=discord.AllowedMentions.none())

    async def transition(self, interaction, cards, finished):
        if interaction.user.id != self.owner or not can_play(interaction):
            await deny(interaction)
            return
        if self.transitioning:
            await interaction.response.defer()
            return
        self.transitioning = True
        try:
            await interaction.response.defer()
            await TableLesson(self.owner, cards, finished).show(interaction)
        except BaseException:
            self.transitioning = False
            raise

    @discord.ui.button(label="試試要牌", style=discord.ButtonStyle.primary, row=0)
    async def hit(self, interaction, button):
        cards = self.cards + 1
        await self.transition(interaction, cards, hand_total(PLAYER[:cards])[0] >= 21)

    @discord.ui.button(label="試試停牌", row=0)
    async def stand(self, interaction, button):
        await self.transition(interaction, self.cards, True)

    @discord.ui.button(label="再試一次", emoji="🔁", row=0)
    async def again(self, interaction, button):
        await self.transition(interaction, 2, False)
