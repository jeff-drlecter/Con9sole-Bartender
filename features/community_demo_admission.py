"""One private rehearsal. The enclosing session authorizes and serializes every click."""
from functools import partial
import sqlite3
import uuid

import discord

from features import community_applications as store
from features.community_application_ui import RESULTS, consent_buttons, require, review_buttons, withdraw_button

# Synthetic identities only. No Discord members or primary account lookups.
_TEAM = (1, 'demo-fc', 1)
_MEMBER = (2, 'demo-applicant')
_OWNER = (_TEAM[0], *_MEMBER)
_HANDLE = 'Demo_FC_01'


class _Panel(discord.ui.View):
    def button(self, label, callback, *, style=discord.ButtonStyle.secondary):
        button = discord.ui.Button(label=label, style=style)

        async def once(click):
            require(not self.is_finished())
            self.stop()
            await callback(click)

        button.callback = once
        self.add_item(button)


class DemoAdmission:
    def __init__(self):
        self._db = sqlite3.connect(':memory:')
        self._closed = False
        try:
            store.create_schema(self._db)
            self._grant = store.configure(*_TEAM, 3, 'demo-pic', 'ea', '測試', None, db=self._db)
        except Exception:
            self.close()
            raise

    def close(self):
        self._closed = True
        self._db.close()

    async def open(self, interaction, *, admin: bool, show):
        require(not self._closed and type(admin) is bool)
        view = _Panel()
        if admin:
            rows = store.queue(*_TEAM, self._grant, db=self._db)
            if rows:
                view.button('核對申請', partial(self._review, request_id=rows[0].request_id, show=show))
            return await show(f'**模擬 PIC (Beta)** · 待批 {len(rows)} 宗。', view)

        view.button('申請入會 (Beta)', partial(self._preview, show=show))
        view.button('我的申請', partial(self._mine, show=show))
        await show('**模擬入會 (Beta)** · 只用假 EA ID，不會更改會員卡或發送通知。', view)

    async def _preview(self, interaction, *, show):
        require(not self._closed)
        try:
            previous = store.preview_version(*_TEAM, self._grant, *_MEMBER, db=self._db)
        except ValueError:
            return await self._mine(interaction, show=show)
        request_id = uuid.uuid4().hex
        view = _Panel()

        async def submit(click):
            require(not self._closed)
            store.submit(*_TEAM, self._grant, *_MEMBER, _HANDLE, request_id, previous=previous, db=self._db)
            result = _Panel()
            result.button('我的申請', partial(self._mine, show=show))
            await show('已送交模擬 PIC 私人核對。請到「我的申請」查看結果或撤回。', result)

        consent_buttons(view, submit, partial(self.open, admin=False, show=show))
        await show(f'**模擬入會 (Beta)** · 假 EA ID `{_HANDLE}`\n'
                   '只向指定模擬 PIC 分享一次，供今次核對。結案、撤回或測試結束即停止查閱。'
                   '\n已看過的資料無法收回。只在「我的申請」查看結果，不會私訊或通知。', view)

    async def _mine(self, interaction, *, show, withdraw=None):
        require(not self._closed)
        if withdraw:
            store.withdraw(*_OWNER, withdraw, db=self._db)
        rows = store.mine(*_OWNER, db=self._db)
        view = _Panel()
        view.button('重新整理', partial(self._mine, show=show))
        if rows and rows[0].status == 'pending':
            view.button('撤回申請', partial(self._withdraw, show=show, request_id=rows[0].request_id))
        lines = [f'`{row.request_id[:8]}` · {RESULTS[row.status]}' for row in rows[:10]]
        await show('**我的申請 (Beta)** · 最近 10 宗模擬申請\n' + ('\n'.join(lines) or '目前沒有申請。'), view)

    async def _withdraw(self, interaction, *, show, request_id):
        require(not self._closed)
        require(any(row.request_id == request_id and row.status == 'pending'
                    for row in store.mine(*_OWNER, db=self._db)))
        view = _Panel()
        withdraw_button(view, partial(self._mine, show=show, withdraw=request_id))
        await show('撤回模擬申請？已看過的資料無法收回。', view)

    async def _review(self, interaction, *, show, request_id, decision=None):
        require(not self._closed)
        detail = store.detail(*_TEAM, self._grant, request_id, db=self._db)
        require((detail.member, detail.joined) == _MEMBER)
        view = _Panel()

        async def confirm(click):
            require(not self._closed)
            store.decide(*_TEAM, self._grant, request_id, decision, db=self._db)
            await show('已記錄模擬決定。結果只會顯示在申請人本人的「我的申請」。', _Panel())

        review = partial(self._review, show=show, request_id=request_id)
        text = f'**模擬 PIC 核對 (Beta)** · {request_id[:8]}\n模擬申請人 · 假 EA ID `{detail.handle}`'
        await show(text + review_buttons(view, decision, review, confirm), view)
