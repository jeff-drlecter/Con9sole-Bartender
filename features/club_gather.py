"""Offer an existing game card before a private preview of a silent interest post."""
import asyncio

import discord

import config
from core.ui import SafeView
from features.menu_actions import is_private_component
from features.plan_browse_ui import clipped, words
from features.plan_services import AccessError
from features.squad_interest_card import FAILURES, NONE, destination, open_interest
from features.squad_plans import tonight_end
from features.squad_tonight_cards import cards_embed, current_cards, query_cards


async def preview(cog, i, source, *, target=None, selected=None):
    # Called only by the owner-bound private board. No writes on this path.
    await i.response.defer(ephemeral=True, thinking=True)
    channel_id = target if target is not None else source.channel
    cross = target is not None
    expires = min(cog.book.clock() + 180, tonight_end(cog.book.clock()))
    try:
        async with asyncio.timeout(15):
            _, channel, game = await destination(cog, i, channel_id, gather=True, board=cross)
            if cross and game != selected:
                raise AccessError("changed")
            checked = await query_cards(cog, i.guild, source.owner, channel.id, game)
            _, channel, current = await destination(cog, i, channel_id, gather=True, board=cross)
            plans, interests = current_cards(cog, checked, source.guild, channel.id, game)
    except AccessError as exc:
        if exc.reason == 'route_changed':
            await i.edit_original_response(content=words(i,
                '請先到遊戲的組隊頻道，再從「我的俱樂部 → 首局指南」選「先揪人，時間再夾」。'
                '找不到頻道？請到 <id:customize> 選擇遊戲。未發布。',
                '請先去遊戲嘅組隊頻道，再喺「我的俱樂部 → 首局指南」揀「先揪人，時間再夾」。'
                '搵唔到頻道？去 <id:customize> 揀遊戲。未出卡。'), view=None, allowed_mentions=NONE)
            return
        await unavailable(i)
        return
    except FAILURES:
        await unavailable(i)
        return
    if game != current or cog.book.clock() >= expires:
        await unavailable(i)
        return
    if plans or interests:
        await i.edit_original_response(embed=cards_embed(i, plans, interests), allowed_mentions=NONE)
        return
    if any(row['owner'] == source.owner and row['guild'] == source.guild
           and row['channel'] == channel_id and row['prompt'] == tonight_end(cog.book.clock())
           for row in cog.book.interests()):
        await i.edit_original_response(content=words(i,
            '今晚已處理過這個頻道的意向卡，請查看原頻道。未建立新卡。',
            '今晚已處理過呢個頻道嘅意向卡，請睇原頻道。冇開新卡。'), view=None, allowed_mentions=NONE)
        return
    title = clipped(game, 80)
    content = words(i,
        f'🌙 **{title}** · 私人預覽\n確認後會在 <#{channel.id}> 靜音發布意向卡，並將你列為發起人。'
        '有人表示有興趣後再定時間。這不會替任何人報名或開啟通知。',
        f'🌙 **{title}** · 私人預覽\n確認後會喺 <#{channel.id}> 靜音出意向卡，你會係發起人。'
        '有人想玩先再夾時間。唔會幫任何人報名或開通知。')
    await i.edit_original_response(content=content, view=ConfirmGather(cog, source, game, expires, target=target),
                                   allowed_mentions=NONE)


async def unavailable(i):
    await i.edit_original_response(content=words(i,
        '暫時無法核對遊戲、權限或原卡。請從 <id:customize> 選擇遊戲，再到該遊戲的組隊頻道重開「首局指南」。未發布。',
        '暫時核對唔到遊戲、權限或原卡。請喺 <id:customize> 揀遊戲，再去該遊戲嘅組隊頻道重開「首局指南」。未出卡。'),
        view=None, allowed_mentions=NONE)


class ConfirmGather(SafeView):
    def __init__(self, cog, source, game, expires, *, target=None):
        self.target = target
        super().__init__(timeout=180)
        self.cog, self.source, self.game, self.expires = cog, source, game, expires

    @discord.ui.button(label='確認靜音發布', style=discord.ButtonStyle.primary)
    async def confirm(self, i, button):
        source = self.source
        now = self.cog.book.clock()
        if (self.is_finished() or not is_private_component(i) or i.user.bot
                or i.user.id != source.owner or i.channel_id != source.channel
                or i.channel is None or i.channel.id != source.channel
                or i.guild is None or not i.guild.id == i.guild_id == source.guild == config.GUILD_ID
                or now >= self.expires):
            await i.response.send_message(words(i, '請重新開啟自己的預覽。', '請重新開自己嘅預覽。'),
                                          ephemeral=True, allowed_mentions=NONE)
            return
        await i.response.defer(ephemeral=True)
        # Same per-member, per-channel night receipt as the existing Welcome flow.
        await open_interest(self.cog, i, i.channel, prompt_id=int(tonight_end(now)),
                            expires=self.expires, expected_game=self.game, board_target=self.target)
