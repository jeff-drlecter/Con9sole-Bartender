"""Member-initiated private shortcuts. Never personalize a shared message."""
import asyncio
import time

import discord

import config
from core.card_navigation import MainMenuButton
from core.private_source import Source, SourceUnavailable
from core.squad_modes import category_game
from core.ui import SafeView
from features.first_72h import FIRST_GAME_LABEL, first_game_steps, in_first_72h
from features.language_preferences import language
from features.plan_browse_ui import clipped, words
from features.squad_plans import tonight_end
from features.squad_reunion import qualified
from features.tonight_matching_ui import Matching, check, open_matching

NONE = discord.AllowedMentions.none()


async def member_context(i, source):
    if source.guild != config.GUILD_ID:
        raise SourceUnavailable()
    member, channel, _ = await asyncio.wait_for(source.resolve(i), timeout=8)
    if (getattr(member, 'pending', True) or not qualified(member)
            or not isinstance(channel, discord.TextChannel)):
        raise SourceUnavailable()
    return member, channel


async def open_hub(i, *, bar=None):
    source = Source(i.user.id, i.guild_id, i.channel_id)
    if bar is None:
        await i.response.defer(ephemeral=True, thinking=True)
    from features.resident_search import feature_mode
    mode = await feature_mode(i, 'club')
    try:
        member, channel = await member_context(i, source)
    except (SourceUnavailable, TimeoutError):
        text = f'請在可讀的社群文字頻道重試。如未驗證，請到 <#{config.WELCOME_CHANNEL_ID}> 按「我是人類」，再從 <id:customize> 選擇遊戲。'
        if bar is not None:
            return await bar.error(i, text, expired=bar.expired())
        await i.edit_original_response(content=text, allowed_mentions=NONE)
        return
    if bar is not None and bar.expired():
        return await bar.error(i, '選單已過期。', expired=True)
    game = category_game(channel)
    newcomer = in_first_72h(getattr(member, 'joined_at', None))
    lines = [f'🧭 **{clipped(member.display_name, 60)} 的俱樂部**']
    if newcomer:
        lines.append(first_game_steps(hk=language(i.user) == 'hk', game=game))
    else:
        lines.extend([f'🎮 {game}' if game else '🎮 <id:customize> · 選擇遊戲後可到各遊戲頻道找隊友。',
                      words(i, '第一次玩？先看新手友善場，有興趣再報名。', '第一次玩？睇吓新手友善場，有興趣先報名。')])
    lines.append('同頻道登記同一遊戲才會互見名稱。登記不會自動報名或私訊。')
    if game:
        lines.append('🌱 新手與願意帶隊的玩家都可選「新手同行」，確認後會取代本頻道今晚的登記。')
    lines.append('玩完可從紀念票讚賞隊友、再約一局。互加好友需要雙方同意。')
    if bar is not None:
        from features.bar_navigation import HINT
        lines.append(HINT)
    view = Hub(source, game, newcomer=newcomer, bar=bar, mine_first=mode == 'mine_first')
    clear = {'embed': None, 'attachments': []} if bar is not None else {}
    await i.edit_original_response(content='\n'.join(lines), view=view, allowed_mentions=NONE, **clear)


async def with_plans(i, action, **kwargs):
    cog = i.client.get_cog('SquadPlans')
    if cog is None:
        await i.response.send_message('組隊助手暫時無法使用，請稍後再試。', ephemeral=True)
        return
    await action(cog, i, **kwargs)


async def first_game(i):
    from features.club_live import open_live
    await with_plans(i, open_live, beginner=True)


class Hub(SafeView):
    def __init__(self, source, game, *, newcomer=False, bar=None, mine_first=False):
        super().__init__(timeout=300)
        self.source, self.game = source, game
        if newcomer:
            self.live.style = discord.ButtonStyle.secondary
            self.starter.style = discord.ButtonStyle.primary
        if not game:
            self.remove_item(self.guided)
        if mine_first:
            # Re-add the same buttons so discord.py recalculates row widths and order.
            buttons = [button for button in self.children if button is not self.mine]
            self.clear_items()
            self.mine.row = 0
            self.add_item(self.mine)
            for button in buttons:
                self.add_item(button)
        self.bar_back_id = None
        if bar is None:
            self.add_item(MainMenuButton(row=3))
        else:
            # add_back keeps navigation alive longer than the original Hub controls.
            self.action_timeout = self.timeout
            self.actions_until = time.monotonic() + self.action_timeout
            self.bar_back_id = bar.add_back(self, row=3)

    async def interaction_check(self, i):
        if not await check(i, self.source):
            return False
        if self.bar_back_id and (i.data or {}).get('custom_id') != self.bar_back_id:
            now = time.monotonic()
            if now >= self.actions_until:
                await i.response.send_message('此操作已過期，請返回主選單再開「我的俱樂部」。', ephemeral=True)
                return False
            self.actions_until = now + self.action_timeout
        return True

    @discord.ui.button(label='即時看板', emoji='🟢', style=discord.ButtonStyle.primary, row=0)
    async def live(self, i, button):
        from features.club_live import open_live
        await with_plans(i, open_live)

    @discord.ui.button(label=FIRST_GAME_LABEL, emoji='🌱', row=0)
    async def starter(self, i, button):
        await first_game(i)

    @discord.ui.button(label='每週回顧', emoji='📷', row=0)
    async def recap(self, i, button):
        from features.club_weekly_recap import open_weekly_recap
        await open_weekly_recap(i)

    @discord.ui.button(label='同好配對', emoji='🤝', row=1)
    async def matching(self, i, button):
        await with_plans(i, open_matching)

    @discord.ui.button(label='新手同行', emoji='🌱', row=1)
    async def guided(self, i, button):
        async def suggest(cog, click):
            # One shared interest label. Merely opening the proposal never opts in.
            await click.response.defer(ephemeral=True, thinking=True)
            panel = Matching(cog, self.source, tonight_end(time.time()))
            await panel.render(click, proposed='新手同行 · ' + self.game)
        await with_plans(i, suggest)

    @discord.ui.button(label='固定小隊', emoji='👥', row=1)
    async def squad(self, i, button):
        from features.club_squad import open_squad
        await open_squad(i, self.source)

    @discord.ui.button(label='活動提案', emoji='📅', row=2)
    async def events(self, i, button):
        from features.club_events import open_events
        await with_plans(i, open_events)

    @discord.ui.button(label='我的約局', emoji='🗓️', row=3)
    async def mine(self, i, button):
        from features.plan_browse_ui import browse
        await with_plans(i, browse, mine=True)

    @discord.ui.button(label='本月精華', emoji='✨', row=2)
    async def highlights(self, i, button):
        from features.club_showcase import open_highlights
        await open_highlights(i)

    @discord.ui.button(label='遊戲試玩', emoji='🕹️', row=2)
    async def playtest(self, i, button):
        from features.club_showcase import open_playtest
        await open_playtest(i)
