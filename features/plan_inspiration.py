"""Private game ideas. Only curated IDs can supply art, links or draft fields."""
import asyncio
from datetime import datetime
import logging
import sqlite3
import time

import discord

from core.channel_names import plain_channel_name
from core.rss_featured import chart_rows
from core.ui import SafeView
from features.plan_browse_ui import words
from features.squad_plans import HK
from features.wording import modal_copy

log = logging.getLogger(__name__)
# Stable fallback order. No assumption that the club has an active lobby.
GAMES = {
    730: ('Counter-Strike 2', '一起熟悉地圖和報點', '先約定地圖、分工和溝通方式', 0xE8A43B),
    578080: ('PUBG: BATTLEGROUNDS', '雙人探索，練習安全轉移', '四人小隊，先安排指揮和路線', 0xC78945),
    570: ('Dota 2', '一起打電腦，試試不同位置', '組五人隊，先確認分路和位置', 0xCE514F),
    413150: ('Stardew Valley', '一起開農場，種菜、釣魚慢慢玩', '先確認平台，再分工耕種和採礦', 0x72B559),
    2325290: ('Sky: Children of the Light', '結伴探索，沿途找個地方拍照', '一起解開季節謎題，輪流帶路', 0x79C9E8),
    2868840: ('Slay the Spire 2', '合作爬塔，邊玩邊認識卡牌', '最多四人，先討論牌組搭配和路線', 0xAF86D8),
    230410: ('Warframe', '一起解鎖星圖', '約定任務目標和戰甲搭配', 0x36B6AD),
    1172470: ('Apex Legends', '先到靶場熱身，再一起練配合', '組排前先確認牌位和角色分工', 0xE4594B),
}


def ranked_games(rss, user_id):
    """Reuse the existing snapshot only. An absent rank is never inferred."""
    now = time.time()
    snapshot = rss.preferences.get_chart()
    if not snapshot or snapshot['fetched'] > now + 300 or snapshot['asof'] > now + 300:
        return {}
    rows = chart_rows(snapshot, rss.digest_config, now, rss.preferences.get(user_id))
    stamp = datetime.fromtimestamp(snapshot['asof'], HK).strftime('%d/%m')
    return {row['appid']: (row['rank'], stamp) for row in rows
            if type(row['appid']) is int and row['appid'] in GAMES
            and type(row['rank']) is int and 1 <= row['rank'] <= 10}


def lobby(i):
    from cogs.squad_plans import allowed, can_read, squad_channel
    from features.squad_game_chat import GAME_CHATS
    choices = [c for c in i.guild.text_channels
               if c.id not in GAME_CHATS and plain_channel_name(c.name) == '公海吹水' and squad_channel(c)
               and can_read(i, c) and allowed(i, c)
               and all(getattr(c.permissions_for(i.guild.me), p) for p in
                       ('view_channel', 'send_messages', 'read_message_history', 'embed_links'))]
    return choices[0] if len(choices) == 1 else None


async def inspire(cog, i):
    await i.response.defer(ephemeral=True, thinking=True)
    ranks = {}
    rss = cog.bot.get_cog('RSSDelivery')
    if rss and rss.public_personal and rss.preferences and rss.store:
        try:
            ranks = await asyncio.to_thread(ranked_games, rss, i.user.id)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, AttributeError, OverflowError) as exc:
            log.warning('Game ideas without Steam ranking: %s', type(exc).__name__)
    deck = Ideas(cog, i, ranks)
    await i.edit_original_response(embed=deck.card(i), view=deck, allowed_mentions=discord.AllowedMentions.none())


class Ideas(SafeView):
    def __init__(self, cog, i, ranks, index=0, destination=None):
        super().__init__(timeout=180)
        self.cog, self.owner, self.guild = cog, i.user.id, i.guild_id
        self.ranks, self.index = ranks, index
        self.order = sorted(GAMES, key=lambda app: ranks.get(app, (99, ''))[0])
        self.app = self.order[index]
        channel = lobby(i)
        self.target = channel.id if channel else None
        if not channel or (destination is not None and self.target != destination):
            self.remove_item(self.draft)
        self.more.label = words(i, '換一款', '換隻遊戲')
        self.choose.placeholder = words(i, '直接選擇遊戲', '直接揀遊戲')
        self.choose.options = [
            discord.SelectOption(label=GAMES[app][0], description=GAMES[app][1],
                                 value=str(app), default=app == self.app)
            for app in self.order
        ]
        self.add_item(discord.ui.Button(label='Steam', url=f'https://store.steampowered.com/app/{self.app}/'))

    def card(self, i):
        title, easy, team, color = GAMES[self.app]
        embed = discord.Embed(title=title, color=color,
            description=f'🌱 **輕鬆入門**　{easy}\n🏆 **團隊挑戰**　{team}')
        embed.set_author(name=words(i, '今晚玩什麼？', '今晚玩咩好？') + f'  ·  {self.index + 1}/{len(self.order)}')
        embed.set_image(url=f'https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{self.app}/header.jpg')
        note = '俱樂部選介'
        if self.app in self.ranks:
            rank, stamp = self.ranks[self.app]
            note = f'Steam PC 人氣榜 #{rank}（{stamp}）'
        embed.set_footer(text=note + ' · 組隊靈感，並非正在招募')
        return embed

    async def interaction_check(self, i):
        from cogs.squad_plans import can_read
        if i.guild_id == self.guild and i.user.id == self.owner and can_read(i):
            return True
        await i.response.send_message(words(i, '請重新開啟自己的約局選單。', '請重新開啟自己嘅約局選單。'), ephemeral=True)
        return False

    @discord.ui.button(label='換一款', style=discord.ButtonStyle.primary)
    async def more(self, i, button):
        await self.show_game(i, (self.index + 1) % len(self.order))

    @discord.ui.select(row=1)
    async def choose(self, i, select):
        if not await self.interaction_check(i):
            return
        values = select.values
        if len(values) != 1 or values[0] not in {str(app) for app in self.order}:
            await i.response.send_message(words(i, '請重新選擇遊戲。', '請重新揀遊戲。'), ephemeral=True)
            return
        await self.show_game(i, self.order.index(int(values[0])))

    async def show_game(self, i, index):
        # Bind each button to the game actually shown, even during rapid clicks.
        page = Ideas(self.cog, i, self.ranks, index, self.target)
        await i.response.edit_message(embed=page.card(i), view=page, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label='公海約局草稿', style=discord.ButtonStyle.success)
    async def draft(self, i, button):
        from cogs.squad_plans import PlanForm
        channel = lobby(i)
        if not channel or channel.id != self.target:
            await i.response.send_message(words(i, '目前無法在公海發起約局。', '暫時喺公海開唔到約局。'), ephemeral=True)
            return
        form = PlanForm(self.cog, channel, seed={'game': GAMES[self.app][0]})
        form.title = '公海吹水｜約局草稿'
        await i.response.send_modal(modal_copy(i.user, form))

    @discord.ui.button(label='返回約局')
    async def back(self, i, button):
        await self.cog.menu_entry(i)
