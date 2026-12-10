from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import discord
import config
from cogs.menu import Menu
from features.menu_views import AdminToolView
from features.squad_phrase_rules import PhraseRules
from features import squad_phrase_rules_ui as ui


class RulesUITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(config, 'GUILD_ID', 1))
        self.store = PhraseRules(Path(self.enterContext(TemporaryDirectory()))/'rules.sqlite3')
        self.enterContext(patch.object(ui, 'get_rules', return_value=self.store))
        self.guild = NS(id=1, fetch_channel=AsyncMock(return_value=NS(id=12, name='FC27組隊')))
        self.owner = self.member(10, True)
        self.fresh = self.enterContext(patch.object(ui, 'fresh_member', new_callable=AsyncMock))
        self.fresh.return_value = self.owner
        self.game = self.enterContext(patch('features.squad_chat_prompt.configured_game', return_value='FC27'))
        self.ctx = ui.Context(10, 1)
        self.menu = object.__new__(Menu)
        self.bot = NS(get_cog=lambda name: self.menu if name == 'Menu' else NS())

    def member(self, uid, admin=False):
        member = MagicMock(spec=discord.Member)
        member.id, member.bot, member.guild = uid, False, self.guild
        member.guild_permissions = discord.Permissions(administrator=admin)
        member.roles = []
        return member

    def inter(self, user=None):
        return NS(user=user or self.owner, guild=self.guild, guild_id=1, client=self.bot,
            response=NS(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(),
                        is_done=MagicMock(return_value=False)), edit_original_response=AsyncMock())

    async def test_menu_navigation_save_restart_and_preview_no_publish(self):
        i = self.inter()
        view = AdminToolView(self.menu, self.owner)
        await next(b for b in view.children if b.item.id == 'admin_squad_assistant').callback(i)
        assistant = i.edit_original_response.call_args.kwargs['view']
        j = self.inter()
        await assistant.rules.callback(j)
        rules = j.edit_original_response.call_args.kwargs['view']
        self.assertTrue(rules.add.disabled)
        k = self.inter()
        await rules.all_games.callback(k)
        all_rules = k.edit_original_response.call_args.kwargs['view']
        submit = self.inter()
        await all_rules.add.callback(submit)
        form = submit.response.send_modal.call_args.args[0]
        form.phrase._value, form.action._value = '今晚有人踢嗎', '招募'
        form.missing._value, form.enabled._value, form.confirm._value = '2', '啟用', '全部'
        saved = self.inter()
        await form.on_submit(saved)
        self.assertEqual(self.store.list(), [])
        draft_view = saved.edit_original_response.call_args.kwargs['view']
        self.assertFalse(draft_view.save.disabled)
        draft_preview = ui.PreviewForm(self.ctx, 12, draft_view.draft, draft_view.state)
        draft_preview.phrase._value = '今晚有人踢嗎'
        tested = self.inter()
        await draft_preview.on_submit(tested)
        self.assertEqual(self.store.list(), [])
        confirm_view = tested.edit_original_response.call_args.kwargs['view']
        self.assertFalse(confirm_view.save.disabled)
        await confirm_view.save.callback(self.inter())
        self.assertEqual(PhraseRules(self.store.path).list()[0].missing, 2)
        preview = ui.PreviewForm(self.ctx, 12)
        preview.phrase._value = '今晚有人踢嗎'
        result = self.inter()
        before = self.store.list()
        await preview.on_submit(result)
        self.assertIn('尚欠 2 人', result.edit_original_response.call_args.kwargs['content'])
        self.assertEqual(before, self.store.list())
        for inter in (i,j,k,saved,result):
            self.assertTrue(inter.response.defer.call_args.kwargs['ephemeral'])
            self.assertEqual(inter.edit_original_response.call_args.kwargs['allowed_mentions'], ui.NONE)

    async def test_interest_preview_describes_opt_in_card(self):
        self.store.save(12, '晚點開團', 'interest')
        form = ui.PreviewForm(self.ctx, 12)
        form.phrase._value = '晚點開團'
        interaction = self.inter()
        await form.on_submit(interaction)
        self.assertIn('先揪人，時間再夾', interaction.edit_original_response.call_args.kwargs['content'])

    async def test_member_helper_hidden_and_forged_entry_denied(self):
        for helper in (False, True):
            member = self.member(20)
            member.roles = [NS(id=30, name='Helper')] if helper else []
            view = AdminToolView(self.menu, member)
            self.assertNotIn('admin_squad_assistant', [b.item.id for b in view.children])
            self.fresh.return_value = member
            i = self.inter(member)
            await ui.open_assistant(i)
            self.assertEqual(i.response.send_message.call_args.args[0], ui.DENIED)

    async def test_save_rechecks_revoked_owner_other_user_and_guild(self):
        for kind in ('revoked', 'other', 'guild', 'route'):
            form = ui.RuleForm(self.ctx, 12)
            form.phrase._value, form.action._value = '一起玩', '約局'
            form.missing._value, form.enabled._value = '', '啟用'
            i = self.inter(self.member(20) if kind == 'other' else None)
            self.fresh.return_value = self.member(10) if kind == 'revoked' else self.owner
            self.game.return_value = '' if kind == 'route' else 'FC27'
            if kind == 'guild':
                i.guild_id = 2
            await form.on_submit(i)
            self.assertEqual(self.store.list(), [])
            self.assertEqual(i.response.send_message.call_args.args[0], ui.DENIED)

    async def test_global_scope_requires_explicit_confirmation(self):
        form = ui.RuleForm(self.ctx, 0)
        form.phrase._value, form.action._value = '一起玩', '約局'
        form.missing._value, form.enabled._value, form.confirm._value = '', '啟用', ''
        await form.on_submit(self.inter())
        self.assertEqual(self.store.list(), [])

    async def test_edit_disable_conflict(self):
        rule = self.store.save(12, '今晚有位嗎', 'join')
        form = ui.RuleForm(self.ctx, 12, rule)
        form.phrase._value, form.action._value = rule.phrase, '約局'
        form.missing._value, form.enabled._value = '', '停用'
        submitted = self.inter()
        await form.on_submit(submitted)
        view = submitted.edit_original_response.call_args.kwargs['view']
        await view.save.callback(self.inter())
        self.assertFalse(self.store.list()[0].enabled)
        stale_view = ui.DraftView(self.ctx, view.draft)
        stale = self.inter()
        await stale_view.save.callback(stale)
        self.assertIn('另一個表單', stale.edit_original_response.call_args.kwargs['content'])

    async def test_final_save_permission_revoked_and_cancel_survives_open_preview(self):
        from features.squad_phrase_rules import Rule
        draft = Rule(12, '一起玩', 'ask', None, True, 0)
        view = ui.DraftView(self.ctx, draft)
        self.fresh.return_value = self.member(10)
        await view.save.callback(self.inter())
        self.assertEqual(self.store.list(), [])
        self.fresh.return_value = self.owner
        preview = ui.PreviewForm(self.ctx, 12, draft, view.state)
        preview.phrase._value = '一起玩'
        await view.cancel.callback(self.inter())
        tested = self.inter()
        await preview.on_submit(tested)
        reopened = tested.edit_original_response.call_args.kwargs['view']
        await reopened.save.callback(self.inter())
        self.assertEqual(self.store.list(), [])
