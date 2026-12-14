"""Reuse the standard time/mode inputs; confirm edits rather than posts a plan."""
from datetime import datetime

import discord

from cogs.squad_plans import PlanForm
from core import squad_modes
from core.ui import SafeView
from features.member_names import member_label
from features.plan_browse_ui import words
from features.plan_delivery import options
from features.plan_delivery_ui import summary
from features.squad_interest_card import FAILURES, authorize, refresh_interest, reply, url
from features.squad_plans import HK, counts, parse_start


class InterestForm(PlanForm):
    def __init__(self, cog, channel, row):
        seed = dict(game=row['game'], party=1, mode=row.get('mode', ''))
        if row.get('focus'):
            seed['mode'] += ' · ' + row['focus']
        if row.get('needed'):
            seed['missing'] = row['needed']
        if row['game'] == squad_modes.TFT and row.get('mode') == squad_modes.DOUBLE_UP:
            seed['missing'] = 1
        super().__init__(cog, channel, seed=seed)
        self.interest_id, self.owner, self.revision = row['id'], row['owner'], row['revision']

    async def on_submit(self, i):
        await i.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                row, member, _, _ = await authorize(self.cog, i, self.interest_id, owner=True)
                if (self.owner != i.user.id or row['revision'] != self.revision or not row['members']
                        or row['status'] != 'open' or self.cog.book.clock() >= row['expires']):
                    raise ValueError('興趣狀態已改變，請從原卡重新設定時間。')
                if self.game.value.strip() != row['game']:
                    raise ValueError('請保留本意向卡的遊戲；其他遊戲可另開約局。')
                party, capacity = counts(self.party.value, self.missing.value)
                start = parse_start(self.start.value, datetime.fromtimestamp(self.cog.book.clock(), HK))
                if start >= row['expires']:
                    raise ValueError('請選本晚截止前的時間；其他日期可另開約局。')
                data = dict(game=row['game'], mode=self.mode.value.strip(), start=start, party=party, capacity=capacity)
                preview = InterestDraft(self.cog, row, member, data)
            await reply(i, preview.summary(), view=preview)
        except FAILURES as exc:
            await reply(i, str(exc) if isinstance(exc, ValueError) else '無法核對原卡或權限，未設定時間。', view=None)


class InterestDraft(SafeView):
    def __init__(self, cog, row, member, data):
        super().__init__(timeout=180)
        self.cog, self.row, self.member, self.data = cog, row, member, data
        self.used = False
        from features.recruit_rank_ui import add_rank
        add_rank(self, data, row['owner'], channel_id=row['channel'])

    def summary(self):
        from features.recruit_rank_ui import draft_rank_line
        return (summary(self.member, self.data, options(self.data['party'], self.data['capacity'], auto=False, notices=False))
            + draft_rank_line(self)
            + '\n確認後把原意向卡更新為正式約局，不會另發一張卡。'
            + '\n興趣名單不會轉為報名；所有隊友需重新按卡報名。'
            + '\n不會自動開啟語音房或發送提醒。')

    @discord.ui.button(label='確認時間，更新原卡', style=discord.ButtonStyle.success)
    async def confirm(self, i, button):
        selected = getattr(self, 'recruit_rank', None)
        was_busy = getattr(self, 'rank_busy', False)

        def check_preview():
            if was_busy or getattr(self, 'rank_busy', False) or getattr(self, 'recruit_rank', None) is not selected:
                raise ValueError('排位已變更，請核對預覽後重新確認。')
            if self.used or self.is_finished():
                raise ValueError('此預覽已處理；請查看原卡。')

        await i.response.defer(ephemeral=True, thinking=True)
        try:
            async with self.cog.lock:
                check_preview()
                row, member, _, _ = await authorize(self.cog, i, self.row['id'], owner=True)
                check_preview()
                row = self.cog.book.reserve_interest_plan(row['id'], i.user.id,
                    self.row['revision'], self.data, owner_label=member_label(member),
                    recruit_rank=selected)
                self.used = True
                refreshed = await refresh_interest(self.cog, row)
            await reply(i, (words(i,
                f"已更新原卡為正式約局：[查看原卡]({url(row)})。原有興趣未轉為確認報名；隊友需到原卡自行報名。未開啟提醒或遊戲訂閱。",
                f"已更新原卡做正式約局：[睇原卡]({url(row)})。原有興趣未轉做確認報名；隊友要去原卡自己報名。未開提醒或遊戲訂閱。") if refreshed else words(i,
                '已保存確認，但未能核實原卡更新；不會另發或通知。原卡確認更新前不會成為正式約局。',
                '已儲存確認，但未核實到原卡更新；唔會另發或通知。確認原卡已更新之前，未算正式約局。')), view=None)
        except FAILURES as exc:
            await reply(i, str(exc) if isinstance(exc, ValueError) else '無法確認原卡更新，請查看原卡；不會另發。', view=None)

    @discord.ui.button(label='取消')
    async def cancel(self, i, button):
        if i.user.id != self.row['owner'] or i.guild_id != self.row['guild'] or i.channel_id != self.row['channel']:
            await i.response.send_message('此預覽不屬於你。', ephemeral=True)
            return
        if self.used or self.is_finished():
            await i.response.send_message('此預覽已處理；請查看原卡。', ephemeral=True)
            return
        self.used = True
        await i.response.edit_message(content='已取消設定時間；原意向卡保持不變。', view=None)
