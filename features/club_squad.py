"""Private fixed squads. The code is shared manually, only with intended players."""
import sqlite3

import discord

from core.card_navigation import MainMenuButton
from core.private_source import SourceUnavailable, visible_people
from core.ui import SafeModal, SafeView
from features.club_hub import NONE, member_context, with_plans
from features.club_squad_store import SquadError, seat
from features.menu_stats import run_stats
from features.squad_reunion import qualified
from features.tonight_matching_ui import check


async def open_squad(i, source, *, modal=False, **change):
    if not await check(i, source, modal=modal):
        return
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        _, channel = await member_context(i, source)
        row = await run_stats(seat, source, **change)
        lines = ['👥 **固定小隊** · 同一頻道限一隊，最多 12 人。']
        if row.code:
            peers = {}

            def accessible(m, ch):
                p = ch.permissions_for(m)
                return not m.pending and qualified(m) and p.view_channel and p.read_message_history

            def remember(m):
                peers[m.id] = m
                return accessible(m, channel)

            people = await visible_people(i.guild, channel, row.peers, eligible=remember)
            _, latest = await member_context(i, source)
            for peer in peers.values():
                peer.guild = latest.guild
            people = [(uid, name) for uid, name in people if accessible(peers[uid], latest)]
            if await run_stats(seat, source) != row:
                raise SourceUnavailable()
            lines += [f'小隊碼 `{row.code}` · 有效至 <t:{row.expiry}:d>。請只私下分享給信任的隊友。',
                      '目前可見的隊友', *['・' + name[:68] for _, name in people]]
            if not people:
                lines.append('暫無可顯示的隊友。請對方在此頻道使用「輸入小隊碼」。')
            lines.append('開啟約局選單不會通知隊友。確認發布的約局依原頻道規則顯示。')
        else:
            lines.append('建立或輸入小隊碼加入，即同意向同隊合資格會員顯示你的暱稱。所有持碼的合資格會員均可加入。'
                         '小隊自建立起有效 90 天，隨時可退出。不會代為報名或私訊。')
        await i.edit_original_response(content='\n'.join(lines), view=Squad(source, row), allowed_mentions=NONE)
    except SquadError as error:
        await i.edit_original_response(content=str(error), allowed_mentions=NONE)
    except (SourceUnavailable, OSError, sqlite3.Error, ValueError):
        await i.edit_original_response(content='暫時無法核對小隊狀態，請重新開啟固定小隊確認。', allowed_mentions=NONE)


class Join(SafeModal):
    def __init__(self, source, revision):
        super().__init__(title='同意向隊友顯示暱稱並加入', timeout=300)
        self.source, self.revision = source, revision
        self.code = discord.ui.TextInput(label='同頻道小隊碼', min_length=16, max_length=16)
        self.add_item(self.code)

    async def on_submit(self, i):
        await open_squad(i, self.source, action='join', modal=True, expected=self.revision,
                         code=self.code.value.strip().lower())


class Squad(SafeView):
    def __init__(self, source, row):
        super().__init__(timeout=300)
        self.source, self.revision = source, row.revision
        for button in ((self.create, self.join) if row.code else (self.leave, self.plan)):
            self.remove_item(button)
        self.add_item(MainMenuButton(row=1))

    async def interaction_check(self, i):
        return await check(i, self.source)

    @discord.ui.button(label='同意並建立', style=discord.ButtonStyle.primary)
    async def create(self, i, button):
        await open_squad(i, self.source, expected=self.revision, action='create')

    @discord.ui.button(label='輸入小隊碼')
    async def join(self, i, button):
        await i.response.send_modal(Join(self.source, self.revision))

    @discord.ui.button(label='約局選單', emoji='📅')
    async def plan(self, i, button):
        await with_plans(i, lambda cog, click: cog.menu_entry(click))

    @discord.ui.button(label='退出小隊')
    async def leave(self, i, button):
        await open_squad(i, self.source, expected=self.revision, action='leave')

    @discord.ui.button(label='重新整理')
    async def refresh(self, i, button):
        await open_squad(i, self.source)
