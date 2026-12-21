"""Exercise actual component callbacks, with no Discord transport or account store."""
import sqlite3
import unittest
from unittest.mock import patch

from features import community_applications as store, game_ids
from features.community_demo_admission import DemoAdmission


class DemoAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for module, name in ((store, 'initialize'), (store, 'connect_sqlite'), (game_ids, 'application_primary')):
            self.enterContext(patch.object(module, name, side_effect=AssertionError('live store used')))
        self.demo = DemoAdmission()
        self.addCleanup(self.demo.close)

    async def show(self, content, view):
        self.assertNotIn('Demo_FC_01', str(view.to_components()))
        self.assertNotIn('<@', content)
        self.text = content
        self.buttons = {item.label: item.callback for item in view.children}

    async def enter(self, admin=False):
        await self.demo.open(object(), admin=admin, show=self.show)

    async def click(self, *labels):
        for label in labels:
            await self.buttons[label](object())

    def rows(self):
        return self.demo._db.execute('SELECT status,handle FROM community_applications ORDER BY rowid').fetchall()

    async def submit(self):
        await self.enter()
        await self.click('申請入會 (Beta)')
        self.assertIn('Demo_FC_01', self.text)
        confirm = self.buttons['同意分享並提交']
        await confirm(object())
        self.assertNotIn('Demo_FC_01', self.text)
        with self.assertRaises(ValueError):
            await confirm(object())

    async def test_single_use_consent_cancel_duplicate_and_withdraw(self):
        await self.enter()
        self.assertNotIn('核對申請', self.buttons)
        await self.click('申請入會 (Beta)')
        cancelled = self.buttons['同意分享並提交']
        await self.click('取消')
        with self.assertRaises(ValueError):
            await cancelled(object())
        self.assertEqual(self.rows(), [])
        await self.submit()
        await self.enter()
        await self.click('申請入會 (Beta)')
        self.assertIn('待遊戲內核對', self.text)
        self.assertNotIn('同意分享並提交', self.buttons)
        self.assertEqual(self.rows(), [('pending', 'Demo_FC_01')])
        await self.enter(True)
        self.assertIn('待批 1 宗', self.text)
        self.assertNotIn('我的申請', self.buttons)
        self.assertNotIn('Demo_FC_01', self.text)
        await self.click('核對申請', '拒絕')
        stale = self.buttons['確認拒絕']
        await self.enter()
        await self.click('我的申請', '撤回申請', '確認撤回')
        self.assertIn('已撤回', self.text)
        self.assertEqual(self.rows(), [('withdrawn', None)])
        await self.submit()
        with self.assertRaises(ValueError):
            await stale(object())
        self.assertEqual(self.rows(), [('withdrawn', None), ('pending', 'Demo_FC_01')])

    async def test_each_decision_requires_confirmation_then_scrubs_handle(self):
        dm = self.enterContext(patch('features.community_application_ui._notify_result'))
        for action, status, message in [('已在遊戲內批准', 'approved', 'PIC 已確認'),
                                        ('拒絕', 'rejected', '未能接納')]:
            await self.submit()
            self.assertEqual(self.demo._db.execute('SELECT * FROM community_result_dm_consent').fetchall(), [])
            await self.enter(True)
            await self.click('核對申請')
            self.assertIn('Demo_FC_01', self.text)
            await self.click(action)
            self.assertEqual(self.rows()[-1], ('pending', 'Demo_FC_01'))
            confirm = self.buttons['確認' + action]
            await confirm(object())
            self.assertNotIn('Demo_FC_01', self.text)
            with self.assertRaises(ValueError):
                await confirm(object())
            self.assertEqual(self.rows()[-1], (status, None))
            await self.enter(True)
            self.assertIn('待批 0 宗', self.text)
            self.assertNotIn('核對申請', self.buttons)
            await self.enter()
            await self.click('我的申請')
            self.assertIn(message, self.text)
            self.assertNotIn('Demo_FC_01', self.text)
            self.assertNotIn('撤回申請', self.buttons)
            dm.assert_not_awaited()

    async def test_parallel_rehearsals_do_not_share_pending_applications(self):
        await self.submit()
        other = DemoAdmission()
        self.addCleanup(other.close)
        await other.open(object(), admin=True, show=self.show)
        self.assertIn('待批 0 宗', self.text)
        await other.open(object(), admin=False, show=self.show)
        await self.click('我的申請')
        self.assertIn('目前沒有申請', self.text)
        other.close()
        await self.enter(True)
        self.assertIn('待批 1 宗', self.text)

    async def test_close_invalidates_both_sides_and_restart_has_no_results(self):
        await self.submit()
        mine = self.buttons['我的申請']
        await self.enter(True)
        await self.click('核對申請', '已在遊戲內批准')
        approve = self.buttons['確認已在遊戲內批准']
        old = self.demo
        old.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            self.rows()
        self.demo = DemoAdmission()
        self.addCleanup(self.demo.close)
        for callback in (mine, approve):
            with self.assertRaises(ValueError):
                await callback(object())
        await self.enter(True)
        self.assertIn('待批 0 宗', self.text)
        await self.enter()
        await self.click('我的申請')
        self.assertIn('目前沒有申請', self.text)
