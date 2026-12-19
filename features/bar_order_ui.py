"""Private, free puzzle. No wallet, XP, public receipt, or scheduled reset."""
import asyncio
from datetime import timedelta
from functools import partial
import secrets
import sqlite3

import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeView
from features.bar_order import puzzle
from features.bar_order_store import answer_daily, open_daily
from features.club_games_ui import can_play, deny
from features.language_preferences import language


def question(owner, *, daily=None, practice=None, solved=False, note=''):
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
    return '\n'.join(lines), game, daily, solved


async def open_practice(inter, path):
    if not can_play(inter):
        await deny(inter)
        return
    view = OrderView(inter.user.id, path)
    await inter.response.send_message(ephemeral=True, **view.render(inter.user))


class OrderView(SafeView):
    def __init__(self, owner, path):
        super().__init__(timeout=900)
        self.owner, self.path = owner, path
        self.busy = False

    def render(self, user, **options):
        # Re-register this same View so discord.py retires the previous IDs
        # and resets one timeout. Never bind an old answer to a new question.
        content, self.game, self.daily, solved = question(user, **options)
        self.clear_items()
        if not solved:
            for index, letter in enumerate('ABC'):
                button = discord.ui.Button(label=letter, style=discord.ButtonStyle.primary, row=0)
                button.callback = partial(self.play, button=button, answer=index)
                self.add_item(button)
        self.practice = discord.ui.Button(label='三杯練習' if self.daily else '再練三杯', row=1)
        self.practice.callback = partial(self.play, button=self.practice)
        self.add_item(self.practice)
        self.challenge = None
        if not self.daily:
            self.challenge = discord.ui.Button(label='每日四杯 · 免費', emoji='🍹', row=1)
            self.challenge.callback = partial(self.play, button=self.challenge, start=True)
            self.add_item(self.challenge)
        home = MainMenuButton(row=2)
        home.callback = partial(self.play, button=home)
        self.add_item(home)
        return dict(content=content, view=self, allowed_mentions=discord.AllowedMentions.none())

    async def play(self, inter, *, button, answer=None, start=False):
        if (inter.user.id != self.owner or not can_play(inter) or inter.message is None
                or inter.message.flags.ephemeral is not True):
            await deny(inter)
            return
        if self.busy or self.is_finished() or button not in self.children:
            await inter.response.defer()
            return
        self.busy = True
        try:
            if isinstance(button, MainMenuButton):
                # Close this game only after Discord confirms in-place navigation.
                # Queued puzzle clicks must never overwrite the new private menu.
                await MainMenuButton.callback(button, inter)
                if inter.response.type == discord.InteractionResponseType.message_update:
                    self.stop()
                return
            await self.advance(inter, answer, start)
        finally:
            self.busy = False

    async def advance(self, inter, answer, start):
        try:
            await inter.response.defer()
            if not can_play(inter) or inter.user.id != self.owner:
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
            previous = self.children, self.game, self.daily, self.practice, self.challenge
            try:
                await inter.edit_original_response(**self.render(inter.user, **options))
            except BaseException:
                # Keep a locally retryable card on a failed response. Reopening
                # the menu also restores the committed daily puzzle.
                items, self.game, self.daily, self.practice, self.challenge = previous
                self.clear_items()
                for item in items:
                    self.add_item(item)
                raise
        except (sqlite3.Error, ValueError):
            await inter.followup.send('暫時無法讀取今日挑戰，請稍後再試。', ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
