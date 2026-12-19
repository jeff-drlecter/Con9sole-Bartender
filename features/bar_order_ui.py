"""Private, free puzzle. No wallet, XP, public receipt, or scheduled reset."""
import asyncio
from datetime import timedelta
from functools import partial
import sqlite3

import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeView
from features.bar_order import puzzle
from features.bar_order_store import answer_daily, open_daily
from features.club_games_ui import can_play, deny
from features.language_preferences import language


def question(owner, daily, note=''):
    hk = language(owner) == 'hk'
    title = '吧枱排單' if hk else '吧台排單'
    game = puzzle(daily.seed)
    subtitle = f'{daily.day:%m/%d} 四杯挑戰 · 每日免費一題'
    lines = [f'🧩 **{title} (Beta)**　{subtitle}']
    if note:
        lines.append(note)
    if daily.solved:
        lines.extend([f'✅ **答案 {"ABC"[game.answer]}**　' + ' → '.join(game.order), game.reason])
        reset = daily.day + timedelta(days=1)
        lines.append(f'今日已完成。下一題於 {reset:%m/%d} 00:00（香港時間）開放。')
    else:
        lines.append('跟住線索，揀出送飲品嘅次序。' if hk else '根據線索，選出送飲品的順序。')
        lines.extend('• ' + clue for clue in game.clues)
        lines.append('')
        lines.extend(f'**{letter}**　' + ' → '.join(option)
                     for letter, option in zip('ABC', game.choices))
        lines.append('答錯可以再試，同一題不限次數。')
    return '\n'.join(lines), game


async def open_challenge(inter, path):
    if not can_play(inter):
        await deny(inter)
        return
    await inter.response.defer(ephemeral=True, thinking=True)
    if not can_play(inter):
        await inter.edit_original_response(content='請重新確認會員資格及頻道權限。')
        return
    try:
        daily = await asyncio.to_thread(open_daily, path, inter.guild_id, inter.user.id)
    except (sqlite3.Error, ValueError):
        await inter.edit_original_response(content='暫時無法讀取今日挑戰，請稍後再試。')
        return
    view = OrderView(inter.user.id, path)
    await inter.edit_original_response(**view.render(inter.user, daily))


class OrderView(SafeView):
    def __init__(self, owner, path):
        super().__init__(timeout=900)
        self.owner, self.path = owner, path
        self.busy = False

    def render(self, user, daily, note=''):
        # Re-register this same View so discord.py retires the previous IDs
        # and resets one timeout. Never bind an old answer to a new question.
        self.daily = daily
        if daily is None:
            content, self.game = '已跨日，請從「俱樂部娛樂」重新開啟今天的挑戰。', None
        else:
            content, self.game = question(user, daily, note)
        self.clear_items()
        if daily and not daily.solved:
            for index, letter in enumerate('ABC'):
                button = discord.ui.Button(label=letter, style=discord.ButtonStyle.primary, row=0)
                button.callback = partial(self.play, button=button, answer=index)
                self.add_item(button)
        home = MainMenuButton(row=1)
        home.callback = partial(self.play, button=home)
        self.add_item(home)
        return dict(content=content, view=self, allowed_mentions=discord.AllowedMentions.none())

    async def play(self, inter, *, button, answer=None):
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
            await self.advance(inter, answer)
        finally:
            self.busy = False

    async def advance(self, inter, answer):
        try:
            await inter.response.defer()
            if not can_play(inter) or inter.user.id != self.owner:
                await inter.followup.send('請重新確認會員資格及頻道權限。', ephemeral=True,
                                          allowed_mentions=discord.AllowedMentions.none())
                return
            current = await asyncio.to_thread(answer_daily, self.path, inter.guild_id,
                                              self.owner, self.daily, answer == self.game.answer)
            note = ''
            if current and not current.solved:
                note = f'再試一次！留意「{self.game.hints[answer]}」這條線索。'
            previous = self.children, self.game, self.daily
            try:
                await inter.edit_original_response(**self.render(inter.user, current, note))
            except BaseException:
                # Keep a locally retryable card on a failed response. Reopening
                # the menu also restores the committed daily puzzle.
                items, self.game, self.daily = previous
                self.clear_items()
                for item in items:
                    self.add_item(item)
                raise
        except (sqlite3.Error, ValueError):
            await inter.followup.send('暫時無法讀取今日挑戰，請稍後再試。', ephemeral=True,
                                      allowed_mentions=discord.AllowedMentions.none())
