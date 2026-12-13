"""Private same-game opt-in matching. No messages, invitations or auto-booking."""
import asyncio
from datetime import datetime
import sqlite3
import time

import discord

import config
from core.private_source import Source, SourceUnavailable, visible_people
from core.ui import SafeView, SafeModal
from features import tonight_matching as store
from features.menu_actions import is_private_component
from features.menu_stats import run_stats
from features.plan_browse_ui import words, clipped
from features.squad_reunion import qualified
from features.squad_plans import HK, tonight_end


async def check(i, source, *, modal=False):
    if (i.user.id == source.owner and i.guild_id == source.guild == config.GUILD_ID
            and i.channel_id == source.channel and (modal or is_private_component(i))):
        return True
    await i.response.send_message(words(i, '請開啟自己的私人配對面板。', '請開啟自己嘅私人配對面板。'), ephemeral=True)
    return False


async def open_matching(cog, i):
    source = Source(i.user.id, i.guild_id, i.channel_id)
    if not await check(i, source):
        return
    await i.response.defer(ephemeral=True)
    await Matching(cog, source, tonight_end(time.time())).render(i)


class Matching(SafeView):
    def __init__(self, cog, source, until):
        super().__init__(timeout=180)
        self.cog, self.source, self.until = cog, source, until
        self.page = 0
        self.lock = asyncio.Lock()

    async def interaction_check(self, i):
        return await check(i, self.source)

    async def resolve(self, i):
        member, channel, _ = await self.source.resolve(i)
        if not qualified(member) or self.until != tonight_end(time.time()):
            raise SourceUnavailable()
        return channel

    async def render(self, i, *, change=None, proposed=None):
        async with self.lock:
            try:
                channel = await self.resolve(i)
                row = await run_stats(store.snapshot, self.source, self.until, change=change, page=self.page)
                names = []
                if proposed is None and row['enabled']:
                    people = await visible_people(i.guild, channel, row['peers'], eligible=lambda member:
                        qualified(member) and channel.permissions_for(member).read_message_history)
                    await self.resolve(i)
                    fresh = await run_stats(store.snapshot, self.source, self.until, page=self.page)
                    if fresh['revision'] == row['revision'] and fresh['game'] == row['game'] and fresh['enabled']:
                        names = [name for uid, name in people if uid in fresh['peers']]
                    row = dict(fresh, conflict=row['conflict'])
                end = datetime.fromtimestamp(self.until, HK).strftime('%d/%m %H:%M')
                lines = ['🤝 **登記今晚有空**', words(i,
                    '只有同一頻道、同一遊戲也主動登記的合資格會員，才可互相看到名稱。隨時可撤回。',
                    '同一頻道、同一遊戲嘅合資格會員都主動登記，先可以互相見到名。隨時可以撤回。'),
                    f'有效至 {end}（UTC+8）', words(i,
                    '不會私訊、提及或自動報名。登記不代表正在上線或已同意某個約局。',
                    '唔會私訊、提及或者自動報名。登記唔代表而家在線，亦唔等於答應咗某一局。')]
                if proposed is not None:
                    lines.extend(['遊戲：'+clipped(proposed, 160), '按「同意並登記」才會讓同遊戲登記者看到你的名稱。'])
                elif not row['enabled']:
                    lines.append(words(i, '尚未登記，選擇遊戲後再確認。請沿用遊戲分類名稱，例如 Apex Legends、EA SPORTS FC、Helldivers 2。',
                                       '未登記，揀遊戲之後再確認。請跟遊戲分類名填，例如 Apex Legends、EA SPORTS FC、Helldivers 2。'))
                else:
                    lines.append('已登記遊戲：'+clipped(row['label'], 160))
                    lines.extend('・'+clipped(name, 60) for name in names)
                    if not names:
                        lines.append(words(i, '這一頁暫時沒有可核對的同遊戲玩家，可稍後重新整理或發起私人約局草稿。',
                                           '呢一頁暫時未有核對到同遊戲玩家，可以稍後重新整理或者開私人約局草稿。'))
                    lines.append(f'第 {self.page+1} 頁 · 遊戲名稱須相同（不分大小寫）')
                if row['conflict']:
                    lines.append('登記已在另一個畫面變更；已顯示最新狀態，未套用舊選擇。')
                self.controls(i, row, proposed)
                await i.edit_original_response(attachments=[], content='\n'.join(lines), embed=None, view=self,
                                               allowed_mentions=discord.AllowedMentions.none())
            except (SourceUnavailable, OSError, ValueError, sqlite3.Error):
                await i.edit_original_response(attachments=[], content=words(i,
                    '暫時無法核對登記或權限，請從今晚入口重新開啟；這不代表沒有玩家。',
                    '暫時核對唔到登記或者權限，請返今晚入口重新開啟；唔代表冇玩家。'),
                    embed=None, view=None, allowed_mentions=discord.AllowedMentions.none())

    def controls(self, i, row, proposed):
        self.clear_items()
        if proposed is not None:
            button = discord.ui.Button(label='同意並登記', style=discord.ButtonStyle.success, row=0)
            async def agree(click):
                if not await self.interaction_check(click):return
                await click.response.defer(ephemeral=True)
                self.page = 0
                await self.render(click, change=(row['revision'], proposed))
            button.callback = agree
            self.add_item(button)
        button = discord.ui.Button(label='選擇／更改遊戲', row=0)
        async def choose(click):
            if await self.interaction_check(click):
                await click.response.send_modal(GameChoice(self))
        button.callback = choose
        self.add_item(button)
        if row['enabled']:
            button = discord.ui.Button(label='撤回登記', row=0)
            async def withdraw(click):
                if not await self.interaction_check(click):return
                await click.response.defer(ephemeral=True)
                self.page = 0
                await self.render(click, change=(row['revision'], None))
            button.callback = withdraw
            self.add_item(button)
        for label, delta in [('上一頁', -1), ('刷新', 0), ('下一頁', 1)]:
            button = discord.ui.Button(label=label, row=1, disabled=(delta<0 and self.page==0) or (delta>0 and not row['more']))
            async def move(click, delta=delta):
                if not await self.interaction_check(click):return
                await click.response.defer(ephemeral=True)
                self.page = max(0, min(store.MAX_PAGE, self.page+delta))
                await self.render(click)
            button.callback = move
            self.add_item(button)
        button = discord.ui.Button(label='發起約局草稿', row=2)
        async def draft(click):
            if not await self.interaction_check(click):return
            # The established destination picker applies its normal permissions.
            # No matched identities, player counts or consent go into that flow.
            await self.cog.choose_destination(click)
        button.callback = draft
        self.add_item(button)
        button = discord.ui.Button(label='返回今晚約局', row=2)
        async def back(click):
            if not await self.interaction_check(click):return
            from features.plan_browse_ui import browse
            await browse(self.cog, click, tonight=True)
        button.callback = back
        self.add_item(button)


class GameChoice(SafeModal):
    def __init__(self, view):
        super().__init__(title='登記今晚想玩的遊戲')
        self.view = view
        self.game = discord.ui.TextInput(label='遊戲名稱（請使用相同名稱配對）',
                                         placeholder='例如 Apex Legends、EA SPORTS FC、Helldivers 2', max_length=80)
        self.add_item(self.game)

    async def on_submit(self, i):
        if not await check(i, self.view.source, modal=True):return
        try:
            label, _ = store.game_key(self.game.value)
        except ValueError as error:
            await i.response.send_message(str(error), ephemeral=True)
            return
        await i.response.defer(ephemeral=True)
        await self.view.render(i, proposed=label)
