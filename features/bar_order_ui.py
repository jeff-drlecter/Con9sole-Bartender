"""Private, free puzzle. No wallet, XP, public receipt, or scheduled reset."""
import asyncio
from datetime import timedelta
import secrets
import sqlite3

import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeView
from features.bar_order import puzzle
from features.bar_order_store import answer_daily, open_daily
from features.club_games_ui import can_play, deny
from features.language_preferences import language


def panel(owner, path, *, daily=None, practice=None, solved=False, note=''):
    hk = language(owner) == 'hk'
    title = '吧枱排單' if hk else '吧台排單'
    if daily is None:
        game = practice or puzzle(secrets.randbits(63), daily=False)
        subtitle = '三杯練習 · 免費不限次'
    else:
        game = puzzle(daily.seed, daily=True)
        solved = daily.solved
        subtitle = f'{daily.day:%m/%d} 四杯挑戰 · 每日免費一題'
    lines = [f'🧩 **{title} (Beta)**　{subtitle}']
    if note:
        lines.append(note)
    if solved:
        lines.extend([f'✅ **答案 {"ABC"[game.answer]}**　' + ' → '.join(game.order), game.reason])
        if daily:
            reset = daily.day + timedelta(days=1)
            lines.append(f'今日已完成。下一題於 {reset:%m/%d} 00:00（香港時間）開放。')
    else:
        lines.append('跟住線索，揀出送飲品嘅次序。' if hk else '根據線索，選出送飲品的順序。')
        lines.extend('• ' + clue for clue in game.clues)
        lines.append('')
        lines.extend(f'**{letter}**　' + ' → '.join(option)
                     for letter, option in zip('ABC', game.choices))
        lines.append('答錯可以再試，同一題不限次數。' if daily else '免費遊玩，不扣幣、不派獎勵。')
    return dict(content='\n'.join(lines), view=OrderView(owner.id, path, game, daily, solved),
                allowed_mentions=discord.AllowedMentions.none())


async def open_practice(inter, path):
    if not can_play(inter):
        await deny(inter)
        return
    await inter.response.send_message(ephemeral=True, **panel(inter.user, path))


class OrderView(SafeView):
    def __init__(self, owner, path, game, daily, solved):
        super().__init__(timeout=900)
        self.owner, self.path, self.game, self.daily = owner, path, game, daily
        self.busy = False
        if not solved:
            for index, letter in enumerate('ABC'):
                button = discord.ui.Button(label=letter, style=discord.ButtonStyle.primary, row=0)

                async def choose(inter, answer=index):
                    await self.play(inter, answer)

                button.callback = choose
                self.add_item(button)
        if daily:
            self.remove_item(self.challenge)
            self.practice.label = '三杯練習'
        self.add_item(MainMenuButton(row=2))

    async def interaction_check(self, inter):
        # Include the shared Home button while a storage callback is in flight.
        if self.busy:
            await inter.response.defer()
            return False
        return True

    @discord.ui.button(label='再練三杯', row=1)
    async def practice(self, inter, button):
        await self.play(inter)

    @discord.ui.button(label='每日四杯 · 免費', emoji='🍹', row=1)
    async def challenge(self, inter, button):
        await self.play(inter, start=True)

    async def play(self, inter, answer=None, *, start=False):
        if (inter.user.id != self.owner or not can_play(inter) or inter.message is None
                or inter.message.flags.ephemeral is not True):
            await deny(inter)
            return
        if self.busy:
            await inter.response.defer()
            return
        self.busy = True
        try:
            await inter.response.defer()
            if not can_play(inter) or inter.user.id != self.owner:
                self.busy = False
                await inter.followup.send('請重新確認會員資格及頻道權限。', ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
                return
            options = {}
            if start:
                options['daily'] = await asyncio.to_thread(open_daily, self.path, inter.guild_id, self.owner)
            elif answer is not None:
                correct = answer == self.game.answer
                if self.daily is None:
                    options.update(practice=self.game, solved=correct)
                else:
                    current = await asyncio.to_thread(answer_daily, self.path, inter.guild_id,
                                                      self.owner, self.daily, correct)
                    if current is None:
                        options['note'] = '已跨日，請按「每日四杯」開啟今天的挑戰。'
                    else:
                        options['daily'] = current
                        correct = current.solved
                if not correct and 'note' not in options:
                    hint = self.game.hints[answer]
                    options['note'] = f'再試一次！留意「{hint}」這條線索。'
            await inter.edit_original_response(**panel(inter.user, self.path, **options))
        except (sqlite3.Error, ValueError):
            self.busy = False
            await inter.followup.send('暫時無法讀取今日挑戰，請稍後再試。', ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
        except BaseException:
            self.busy = False
            raise
