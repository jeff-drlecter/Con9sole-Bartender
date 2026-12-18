"""Offer an existing game card before a private preview of a silent interest post."""
import asyncio

import discord

import config
from core.squad_modes import PLAN_MODES
from core.ui import SafeView
from features.first_72h import FIRST_GAME_LABEL
from features.menu_actions import is_private_component
from features.plan_browse_ui import clipped, words
from features.plan_services import AccessError
from features.squad_interest_card import FAILURES, NONE, destination, open_interest
from features.squad_plans import tonight_end
from features.squad_recommend import checked_rooms, visible_rooms
from features.squad_tonight_cards import cards_embed, current_cards, query_cards


def same_source(i, source):
    return (not i.user.bot and i.user.id == source.owner and i.channel is not None
            and i.channel.id == i.channel_id == source.channel and i.guild is not None
            and i.guild.id == i.guild_id == source.guild == config.GUILD_ID)


async def preview(cog, i, source, *, target=None, selected=None, mode=None):
    # PromptView has already deferred a new private reply before authorizing.
    if not hasattr(source, 'prompt_id'):
        await i.response.defer(ephemeral=True, thinking=True)
    now = cog.book.clock()
    expires = min(now + 180, tonight_end(now), getattr(source, 'expires', now + 180))
    prompt_id = getattr(source, 'prompt_id', tonight_end(now))
    if (not same_source(i, source) or now >= expires or type(prompt_id) is not int or prompt_id <= 0
            or (hasattr(source, 'prompt_id') and target is not None)):
        await unavailable(i)
        return
    await show_preview(cog, i, source, target, selected, mode, expires, prompt_id)


async def show_preview(cog, i, source, target, selected, mode, expires, prompt_id, *, keep_context=True):
    channel_id = target if target is not None else source.channel
    cross = target is not None
    try:
        async with asyncio.timeout(15):
            _, channel, game = await destination(cog, i, channel_id, gather=True, board=cross)
            if (cross or selected is not None) and game != selected:
                raise AccessError("changed")
            checked = await query_cards(cog, i.guild, source.owner, channel.id, game)
            live = await checked_rooms(cog, i, game, channel_id)
            member, channel, current = await destination(cog, i, channel_id, gather=True, board=cross)
            rooms = visible_rooms(cog, live, member)
            plans, interests = current_cards(cog, checked, source.guild, channel.id, game)
    except AccessError as exc:
        if exc.reason == 'route_changed':
            await i.edit_original_response(content=words(i,
                f'請先到遊戲的組隊頻道，再從「我的俱樂部 → {FIRST_GAME_LABEL}」選「先揪人，時間再夾」。'
                '找不到頻道？請到 <id:customize> 選擇遊戲。未發布。',
                f'請先去遊戲嘅組隊頻道，再喺「我的俱樂部 → {FIRST_GAME_LABEL}」揀「先揪人，時間再夾」。'
                '搵唔到頻道？去 <id:customize> 揀遊戲。未出卡。'), embed=None, view=None, allowed_mentions=NONE)
            return
        await unavailable(i)
        return
    except FAILURES:
        await unavailable(i)
        return
    if (game != current or cog.book.clock() >= expires
            or mode is not None and mode not in PLAN_MODES.get(game, ())):
        await unavailable(i)
        return
    request = getattr(source, 'request', None) if keep_context else None
    if request and request.mode != mode:
        request = None
    if plans or interests or any(r['availability'] == 'open' for r in rooms):
        await i.edit_original_response(content=None, embed=cards_embed(i, plans, interests,
                                       request=request, rooms=rooms),
                                       view=None, allowed_mentions=NONE)
        return
    if any(row['owner'] == source.owner and row['guild'] == source.guild
           and row['channel'] == channel_id and row['prompt'] == prompt_id
           for row in cog.book.interests()):
        await i.edit_original_response(content=words(i,
            '今晚已處理過這個頻道的意向卡，請查看原頻道。未建立新卡。',
            '今晚已處理過呢個頻道嘅意向卡，請睇原頻道。冇開新卡。'), embed=None, view=None, allowed_mentions=NONE)
        return
    title = clipped(game, 80)
    content = words(i,
        f'🌙 **{title}** · 私人預覽\n確認後會在 <#{channel.id}> 靜音發布意向卡，並將你列為發起人。'
        '有人表示有興趣後再定時間。這不會替任何人報名或開啟通知。',
        f'🌙 **{title}** · 私人預覽\n確認後會喺 <#{channel.id}> 靜音出意向卡，你會係發起人。'
        '有人想玩先再夾時間。唔會幫任何人報名或開通知。')
    if game in PLAN_MODES:
        content += "\n" + words(i, "玩法（選填）：", "玩法（可唔揀）：") + (mode or "不限")
    context = {}
    if request and mode:
        focus = request.focus
        if focus:
            context['focus'] = focus
            content += '\n' + words(i, '一併顯示：', '一齊顯示：') + focus
        if request.missing:
            context['needed'] = request.missing
            content += '\n' + words(i, f'尚缺 {request.missing} 人', f'仲欠 {request.missing} 人')
    view = ConfirmGather(cog, source, game, expires, target=target, mode=mode, prompt_id=prompt_id, i=i)
    view.context = context
    embed = cards_embed(i, [], [], request=request, rooms=rooms) if rooms else None
    message = await i.edit_original_response(content=content, view=view, allowed_mentions=NONE, embed=embed)
    view.preview_id = message.id


async def unavailable(i):
    await i.edit_original_response(embed=None, content=words(i,
        f'暫時無法核對遊戲、權限或原卡。請從 <id:customize> 選擇遊戲，再到該遊戲的組隊頻道重開「{FIRST_GAME_LABEL}」。未發布。',
        f'暫時核對唔到遊戲、權限或原卡。請喺 <id:customize> 揀遊戲，再去該遊戲嘅組隊頻道重開「{FIRST_GAME_LABEL}」。未出卡。'),
        view=None, allowed_mentions=NONE)


class ConfirmGather(SafeView):
    def __init__(self, cog, source, game, expires, *, target, mode, prompt_id, i):
        super().__init__(timeout=180)
        self.cog, self.source, self.game, self.expires = cog, source, game, expires
        self.target, self.mode, self.prompt_id = target, mode, prompt_id
        self.preview_id = None
        self.context = {}
        modes = PLAN_MODES.get(game, ())
        if modes:
            self.pick.placeholder = words(i, '選擇玩法（選填）', '揀玩法（可唔揀）')
            self.pick.options = [discord.SelectOption(label='不限玩法', value='__any__', default=mode is None)]
            self.pick.options.extend(discord.SelectOption(label=m, value=m, default=m == mode) for m in modes)
        else:
            self.remove_item(self.pick)

    async def claim(self, i, mode):
        if (self.is_finished() or not is_private_component(i) or not same_source(i, self.source)
                or self.preview_id is None or getattr(i.message, 'id', None) != self.preview_id
                or self.cog.book.clock() >= self.expires
                or mode is not None and mode not in PLAN_MODES.get(self.game, ())):
            await i.response.send_message(words(i, '請重新開啟自己的預覽。', '請重新開自己嘅預覽。'),
                                          ephemeral=True, allowed_mentions=NONE)
            return False
        # Consume this exact preview before yielding. A selection creates a fresh
        # view with new component IDs, so a stale confirm cannot publish another mode.
        self.stop()
        await i.response.defer(ephemeral=True)
        return True

    @discord.ui.select(row=0)
    async def pick(self, i, select):
        values = select.values
        mode = values[0] if len(values) == 1 and isinstance(values[0], str) else ''
        if mode == '__any__' and self.game in PLAN_MODES:
            mode = None
        if await self.claim(i, mode):
            await show_preview(self.cog, i, self.source, self.target, self.game, mode,
                               self.expires, self.prompt_id, keep_context=bool(self.context) and self.mode == mode)

    @discord.ui.button(label='確認靜音發布', style=discord.ButtonStyle.primary, row=1)
    async def confirm(self, i, button):
        if await self.claim(i, self.mode):
            await open_interest(self.cog, i, i.channel, prompt_id=self.prompt_id,
                                expires=self.expires, expected_game=self.game, board_target=self.target,
                                **({'mode': self.mode} if self.mode else {}), **self.context)
