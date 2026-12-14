"""Synthetic public callbacks -> private modal/preview -> same-message formal plan."""
import asyncio
import copy
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import config
import discord
from cogs.squad_plans import PlanView, SquadPlans
from core import squad_modes
from features.plan_services import AccessError
from features.squad_interest_card import InterestView, interest_card, open_interest
from features.squad_interest_card_form import InterestDraft, InterestForm
from features.squad_plans import HK, PlanBook


class InterestFixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'plans.json'
        self.now = datetime(2026, 12, 15, 20, 0, tzinfo=HK).timestamp()
        self.book = PlanBook(self.path, clock=lambda: self.now)
        self.owner = N(id=2, bot=False, pending=False, roles=[], display_name='Synthetic owner', name='synthetic')
        self.guild = N(id=config.GUILD_ID, me=N(id=9), fetch_member=AsyncMock(return_value=N(id=9)))
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.id, self.channel.guild = 30, self.guild
        self.channel.name = 'fc-吹水組隊💬'
        self.channel.category_id, self.channel.category = 50, N(name='EA SPORTS FC synthetic test')
        self.channel.permissions_for.return_value = N(view_channel=True, send_messages=True,
                                                      read_message_history=True, embed_links=True)
        self.message = N(id=300, author=N(id=9), content='', edit=AsyncMock())
        self.channel.send = AsyncMock(return_value=self.message)
        self.channel.fetch_message = AsyncMock(return_value=self.message)
        self.routes = {'50': 30}
        self.bot = N(user=N(id=9), fetch_channel=AsyncMock(return_value=self.channel),
            get_channel=lambda id: self.channel, add_view=MagicMock(), is_ready=lambda: True,
            get_cog=lambda name: N(state={'settings': {'routes': self.routes}}) if name == 'SquadCards' else None)
        self.cog = N(book=self.book, bot=self.bot, lock=asyncio.Lock(),
            delivery=MagicMock(), tick=MagicMock(), refresh=AsyncMock(), assembly_delivery=N(tick=AsyncMock()))
        p = patch('features.squad_interest_card.fresh_source', new=AsyncMock(side_effect=self.fresh_source))
        self.fresh = p.start()
        self.addCleanup(p.stop)
        p = patch('features.plan_services.fresh_source', new=AsyncMock(side_effect=self.fresh_source))
        p.start()
        self.addCleanup(p.stop)
        p = patch('cogs.squad_plans.allowed', return_value=True)
        self.allowed = p.start()
        self.addCleanup(p.stop)

    async def fresh_source(self, guild, actor, channel):
        return (self.owner if actor == 2 else N(id=actor, roles=[], bot=False)), self.channel

    def interaction(self, actor=2, **changes):
        data = dict(guild=self.guild, guild_id=self.guild.id, channel=self.channel, channel_id=30,
            user=self.owner if actor == 2 else N(id=actor, roles=[], bot=False), message=self.message,
            response=N(defer=AsyncMock(), send_message=AsyncMock(), send_modal=AsyncMock(),
                       edit_message=AsyncMock(), is_done=lambda: False),
            edit_original_response=AsyncMock(), followup=N(send=AsyncMock()))
        data.update(changes)
        return N(**data)

    def private(self, actor=2):
        return self.interaction(actor, message=N(id=400, flags=discord.MessageFlags(ephemeral=True)),
                                type=discord.InteractionType.component)

    async def gather(self):
        from core.private_source import Source
        from features.club_live import LiveBoard
        board = LiveBoard(self.cog, Source(2, self.guild.id, 30), True)
        click = self.private()
        click.edit_original_response.return_value = N(id=400)
        await board.gather.callback(click)
        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        return click.edit_original_response.await_args.kwargs



class InterestLifecycle(InterestFixture, unittest.IsolatedAsyncioTestCase):
    async def test_board_preview_then_competing_confirm_reuses_silent_card(self):
        view = (await self.gather())['view']
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())
        await view.confirm.callback(self.private(actor=9))
        self.channel.send.assert_not_awaited()
        await asyncio.gather(view.confirm.callback(self.private()), view.confirm.callback(self.private()))
        self.channel.send.assert_awaited_once()
        sent = self.channel.send.await_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.book.interests()[0]['members'], [])
        self.assertFalse(self.book.all())
        repeated = await self.gather()
        self.assertIn('/30/300', str(repeated['embed'].to_dict()))
        self.assertIsNone(repeated.get('view'))

    async def test_board_confirm_rejects_expiry_other_game_or_lost_access(self):
        view = (await self.gather())['view']
        self.allowed.return_value = False
        await view.confirm.callback(self.private())
        self.allowed.return_value = True
        view = (await self.gather())['view']
        with patch('features.squad_chat_prompt.configured_game', return_value='Changed'):
            await view.confirm.callback(self.private())
        view = (await self.gather())['view']
        self.now += 180
        await view.confirm.callback(self.private())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())

    async def test_board_pending_or_route_removed_during_final_lookup_blocks_send(self):
        self.owner.pending = True
        self.assertIsNone((await self.gather())['view'])
        self.owner.pending = False
        view = (await self.gather())['view']
        self.owner.pending = True
        await view.confirm.callback(self.private())
        self.owner.pending = False
        view = (await self.gather())['view']
        self.guild.fetch_member.reset_mock()
        async def remove_route(uid):
            if self.guild.fetch_member.await_count == 2:
                self.routes.clear()
            return N(id=uid)
        self.guild.fetch_member.side_effect = remove_route
        await view.confirm.callback(self.private())
        self.channel.send.assert_not_awaited()
        self.assertFalse(self.book.interests())

    async def test_board_old_receipt_never_claims_success_or_reveals_stale_link(self):
        from features.squad_plans import tonight_end
        view = (await self.gather())['view']
        row = await self.opened(prompt=tonight_end(self.now))
        self.book.state['interests'][row['id']]['game'] = 'Former route'
        i = self.private()
        await view.confirm.callback(i)
        self.channel.send.assert_awaited_once()
        reply = i.edit_original_response.await_args.kwargs['content']
        self.assertIn('未另發', reply)
        self.assertNotIn('discord.com', reply)
        self.assertNotIn('已計入', reply)
        self.assertIsNone((await self.gather())['view'])

    async def test_board_expired_during_send_does_not_claim_open_card(self):
        from features.squad_plans import tonight_end
        self.now = tonight_end(self.now) - 1
        view = (await self.gather())['view']
        async def delayed(**kwargs):
            self.now += 2
            return self.message
        self.channel.send.side_effect = delayed
        i = self.private()
        await view.confirm.callback(i)
        self.assertEqual(self.book.interests()[0]['status'], 'expired')
        self.assertIn('已截止', i.edit_original_response.await_args.kwargs['content'])

    async def opened(self, prompt=100):
        click = self.interaction()
        await open_interest(self.cog, click, self.channel, prompt_id=prompt, expires=self.now+600)
        return self.cog.book.interests()[-1]

    async def click(self, action, actor=3, row=None, **changes):
        row = row or self.cog.book.interests()[0]
        view = InterestView(self.cog, row)
        i = self.interaction(actor, **changes)
        button = next(b for b in view.children if b.custom_id.endswith(':' + action))
        await button.callback(i)
        return i

    async def preview(self, row=None):
        row = row or self.cog.book.interests()[0]
        i = await self.click('time', actor=2, row=row)
        modal = i.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, InterestForm)
        self.assertEqual(modal.party.default, '1')
        self.assertEqual(modal.mode.default, '')
        self.assertIn('2130', modal.start.placeholder)
        modal.game._value, modal.start._value, modal.mode._value = row['game'], '2130', 'PS5 / Clubs'
        modal.party._value, modal.missing._value = '1', '2'
        submit = self.interaction()
        await modal.on_submit(submit)
        draft = submit.edit_original_response.await_args.kwargs['view']
        self.assertIsInstance(draft, InterestDraft)
        self.assertIn('興趣名單不會轉為報名', draft.summary())
        return draft

    async def reload(self):
        self.book = self.cog.book = PlanBook(self.path, clock=lambda: self.now)
        await SquadPlans.cog_load(self.cog)

    async def tick(self):
        await SquadPlans.tick.coro(self.cog)

    async def test_double_up_survives_restart_and_prefills_same_card_after_interest(self):
        self.channel.category.name = squad_modes.TFT
        self.channel.name = 'tft-吹水組隊💬'
        await open_interest(self.cog, self.private(), self.channel, prompt_id=100, expires=self.now+600,
                            expected_game=squad_modes.TFT, mode=squad_modes.DOUBLE_UP)
        sent = self.channel.send.await_args.kwargs
        self.assertTrue(sent['silent'])
        self.assertEqual(sent['allowed_mentions'].to_dict(), {'parse': []})
        self.assertIn(squad_modes.DOUBLE_UP, str(sent['embed'].to_dict()))
        self.assertNotIn('Synthetic', str(sent['embed'].to_dict()))
        await self.reload()
        row = self.book.interests()[0]
        self.assertEqual(row['mode'], squad_modes.DOUBLE_UP)
        self.assertEqual(row['members'], [])
        (await self.click('time', actor=2)).response.send_modal.assert_not_awaited()
        await self.click('join', actor=3)
        self.assertIn(squad_modes.DOUBLE_UP, str(self.message.edit.await_args.kwargs['embed'].to_dict()))
        click = await self.click('time', actor=2)
        modal = click.response.send_modal.await_args.args[0]
        self.assertEqual((modal.mode.default, modal.party.default, modal.missing.default),
                         (squad_modes.DOUBLE_UP, '1', '1'))
        modal.start._value = '2130'
        submit = self.interaction()
        await modal.on_submit(submit)
        draft = submit.edit_original_response.await_args.kwargs['view']
        self.assertIn(squad_modes.DOUBLE_UP, draft.summary())
        from features.recruit_rank import declaration
        self.assertTrue(any(getattr(b, 'label', '') == '我的排位（選填）' for b in draft.children))
        draft.recruit_rank = declaration('duo', '翡翠')
        self.assertNotIn('recruit_ranks', self.book.state)
        self.assertEqual(self.book.all(), [])
        await draft.confirm.callback(self.interaction())
        plan = self.book.get(row['id'])
        self.assertEqual(plan['recruit_rank'], draft.recruit_rank)
        self.assertEqual(list(self.book.state['recruit_ranks'].values()), [draft.recruit_rank])
        self.assertEqual((plan['mode'], plan['capacity'], plan['message']),
                         (squad_modes.DOUBLE_UP, 2, self.message.id))
        self.assertEqual(plan['members'], [])
        self.assertEqual(plan['reminders'], [])
        self.assertNotIn('delivery', plan)
        self.channel.send.assert_awaited_once()

    async def test_different_valid_modes_never_duplicate_or_replace_original_selection(self):
        for prompt, mode in ((100, 'Clubs Rush'), (100, 'UT Rush'), (101, 'UT Rush')):
            await open_interest(self.cog, self.private(), self.channel, prompt_id=prompt,
                                expires=self.now+600, expected_game='EA SPORTS FC', mode=mode)
        self.channel.send.assert_awaited_once()
        self.assertEqual([row['mode'] for row in self.book.interests()], ['Clubs Rush'])
        await self.click('join', actor=3)
        modal = (await self.click('time', actor=2)).response.send_modal.await_args.args[0]
        self.assertEqual(modal.mode.default, 'Clubs Rush')
        self.assertEqual(modal.missing.default, '')
        self.assertEqual(self.book.all(), [])

    async def test_wrong_game_invalid_mode_or_changed_route_never_reserves_or_sends(self):
        for mode in (squad_modes.DOUBLE_UP, '', 'Clubs Rush ', '@everyone', 1, ['UT Rush']):
            with self.subTest(mode=mode):
                click = self.private()
                await open_interest(self.cog, click, self.channel, prompt_id=100, expires=self.now+600,
                                    expected_game='EA SPORTS FC', mode=mode)
                self.assertIn('玩法', click.edit_original_response.await_args.kwargs['content'])
                with self.assertRaises(ValueError):
                    self.book.begin_interest(guild=self.guild.id, channel=30, owner=2, prompt=100,
                                             game='EA SPORTS FC', mode=mode)
        with patch('features.squad_chat_prompt.configured_game', side_effect=['EA SPORTS FC', 'GTA']):
            await open_interest(self.cog, self.private(), self.channel, prompt_id=100, expires=self.now+600,
                                expected_game='EA SPORTS FC', mode='UT Rush')
        self.assertEqual(self.book.interests(), [])
        self.channel.send.assert_not_awaited()

    async def test_legacy_interest_without_mode_remains_editable_and_corrupt_mode_is_rejected(self):
        row = await self.opened()
        self.assertNotIn('mode', row)
        await self.reload()
        await self.click('join', actor=3)
        modal = (await self.click('time', actor=2)).response.send_modal.await_args.args[0]
        self.assertEqual((modal.mode.default, modal.missing.default), ('', ''))
        state = json.loads(self.path.read_text())
        for invalid in (False, [], '', 'x' * 81):
            state['interests'][row['id']]['mode'] = invalid
            self.path.write_text(json.dumps(state))
            before = self.path.read_bytes()
            with self.assertRaises(ValueError):
                PlanBook(self.path)
            self.assertEqual(self.path.read_bytes(), before)

    async def test_complete_real_callback_lifecycle_same_card_no_rsvp_no_pings(self):
        row = await self.opened()
        self.assertEqual(self.book.all(), [])
        self.assertTrue(row['analytics_test'])
        self.assertEqual(self.channel.send.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertTrue(self.channel.send.await_args.kwargs['silent'])
        await self.click('join', 3)
        await self.click('join', 4)
        await self.click('leave', 3)
        self.assertEqual(self.book.interest(row['id'])['members'], [4])
        public = interest_card(self.book.interest(row['id'])).to_dict()
        self.assertIn('有興趣 2 人', public['description'])
        self.assertNotIn('Synthetic', json.dumps(public))
        self.assertNotIn('<@', json.dumps(public))
        self.assertEqual(self.book.all(), [])
        draft = await self.preview()
        self.assertEqual(self.book.all(), [])
        await draft.confirm.callback(self.interaction())
        plan = self.book.get(row['id'])
        self.assertEqual(plan['message'], self.message.id)
        self.assertEqual(plan['party'], 1)
        self.assertEqual(plan['capacity'], 3)
        self.assertEqual(plan['members'], [])
        self.assertEqual(plan['reminders'], [])
        self.assertTrue(plan['analytics_test'])
        for field in ('voice', 'assembly', 'delivery'):
            self.assertNotIn(field, plan)
        self.assertIsInstance(self.message.edit.await_args.kwargs['view'], PlanView)
        self.assertEqual(self.message.edit.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.book.interest(row['id'])['status'], 'converted')
        await draft.confirm.callback(self.interaction())
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.book.all()), 1)
        await self.reload()
        restored = [call.args[0] for call in self.bot.add_view.call_args_list]
        self.assertTrue(any(isinstance(v, PlanView) for v in restored))
        self.assertFalse(any(isinstance(v, InterestView) for v in restored))
        # The standard RSVP callback works after conversion; prior interest was never RSVP.
        view = PlanView(self.cog, self.book.get(row['id']))
        with patch('features.plan_services.source', new=AsyncMock(return_value=(N(id=4), self.channel))):
            await view.children[0].callback(self.interaction(4))
        self.assertEqual(self.book.get(row['id'])['members'], [4])
        self.assertEqual(self.book.get(row['id'])['reminders'], [])

    async def test_waiting_for_permissions_cannot_extend_original_prompt_expiry(self):
        deadline = self.now + 600
        async def delay(*args):
            self.now = deadline
            return await self.fresh_source(*args)
        self.fresh.side_effect = delay
        click = self.interaction()
        await open_interest(self.cog, click, self.channel, prompt_id=100, expires=deadline)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.book.interests(), [])
        self.assertIn('已到期', click.edit_original_response.await_args.kwargs['content'])

    async def test_same_prompt_concurrent_click_and_restart_never_resends(self):
        await asyncio.gather(*(open_interest(self.cog, self.interaction(), self.channel, prompt_id=100, expires=self.now+600) for _ in range(8)))
        self.assertEqual(len(self.book.interests()), 1)
        self.channel.send.assert_awaited_once()
        await self.reload()
        self.assertTrue(any(isinstance(call.args[0], InterestView) for call in self.bot.add_view.call_args_list))
        await open_interest(self.cog, self.interaction(), self.channel, prompt_id=100, expires=self.now+600)
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.book.all(), [])

    async def test_lost_send_and_receipt_write_response_never_reposts(self):
        self.channel.send.side_effect = OSError('lost response')
        row = await self.opened()
        self.assertEqual(row['status'], 'posting')
        self.assertIsNone(row['message'])
        await self.reload()
        self.channel.send.side_effect = None
        await self.opened()
        self.channel.send.assert_awaited_once()
        await self.tick()
        self.assertEqual(self.book.all(), [])
        self.channel.send.reset_mock()
        # A second prompt in the same evening cannot bypass an uncertain send.
        await self.opened(prompt=101)
        self.channel.send.assert_not_awaited()
        self.now += 86400
        with patch.object(self.book, 'publish_interest', side_effect=OSError('disk full')):
            await self.opened(prompt=102)
        await self.reload()
        await self.opened(prompt=102)
        self.channel.send.assert_awaited_once()

    async def test_many_voluntary_members_repeat_join_leave_is_idempotent(self):
        row = await self.opened()
        await asyncio.gather(*(self.click('join', actor) for actor in range(3, 13)))
        await asyncio.gather(*(self.click('join', 3) for _ in range(4)))
        self.assertEqual(len(self.book.interest(row['id'])['members']), 10)
        await asyncio.gather(*(self.click('leave', 3) for _ in range(4)))
        self.assertEqual(len(self.book.interest(row['id'])['members']), 9)
        await self.click('join', 2)
        self.assertNotIn(2, self.book.interest(row['id'])['members'])
        self.assertIn('有興趣 10 人', self.message.edit.await_args.kwargs['embed'].description)

    async def test_different_askers_concurrent_creation_reuses_one_card(self):
        interactions = [self.interaction(actor) for actor in range(2, 10)]
        await asyncio.gather(*(open_interest(self.cog, i, self.channel,
            prompt_id=100 + i.user.id, expires=self.now + 600) for i in interactions))
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.book.interests()), 1)
        self.assertEqual(self.book.interests()[0]['members'], [])
        self.assertEqual(self.book.all(), [])
        await self.reload()
        repeated = self.interaction(10)
        await open_interest(self.cog, repeated, self.channel, prompt_id=120, expires=self.now + 600)
        self.channel.send.assert_awaited_once()
        self.assertIn('/300)', str(repeated.edit_original_response.await_args.kwargs['embed'].to_dict()))

    async def test_discovery_wrong_author_or_deleted_original_never_creates_replacement(self):
        await self.opened()
        self.message.author.id = 10
        await open_interest(self.cog, self.interaction(3), self.channel, prompt_id=101, expires=self.now + 600)
        self.message.author.id = 9
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='gone'), 'gone')
        await open_interest(self.cog, self.interaction(3), self.channel, prompt_id=102, expires=self.now + 600)
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.book.interests()), 1)
        self.assertEqual(self.book.interests()[0]['members'], [])

    async def test_interest_receipts_distinguish_opt_in_from_confirmed_rsvp_and_locale(self):
        row = await self.opened()
        roles = [N(name='語境偏好｜香港', managed=False, permissions=N(value=0))]
        i = self.interaction(3, user=N(id=3, roles=roles))
        await InterestView(self.cog, row).handle(i, 'join')
        content = i.edit_original_response.await_args.kwargs['content']
        self.assertIn('已記錄「有興趣」，未確認報名', content)
        self.assertIn('去原卡自己報名', content)
        self.assertIn('/300)', content)
        self.assertEqual(i.edit_original_response.await_args.kwargs['allowed_mentions'].to_dict(), {'parse': []})
        self.assertEqual(self.book.all(), [])
        leave = await self.click('leave', 3)
        self.assertIn('未變更任何正式約局報名', leave.edit_original_response.await_args.kwargs['content'])
        self.assertEqual(self.book.interest(row['id'])['members'], [])

    async def test_saved_interest_with_unconfirmed_refresh_has_accurate_private_receipt(self):
        row = await self.opened()
        self.message.edit.side_effect = OSError('response lost')
        i = await self.click('join', 3)
        self.assertEqual(self.book.interest(row['id'])['members'], [3])
        content = i.edit_original_response.await_args.kwargs['content']
        self.assertIn('已記錄「有興趣」', content)
        self.assertIn('原卡顯示暫未確認更新', content)
        self.assertIn('尚未確認報名', content)
        self.channel.send.assert_awaited_once()

    async def test_owner_time_requires_interest_and_private_preview(self):
        await self.opened()
        first = await self.click('time', 2)
        first.response.send_modal.assert_not_awaited()
        await self.click('join', 3)
        other = await self.click('time', 3)
        other.response.send_modal.assert_not_awaited()
        await self.preview()
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interests()[0]['status'], 'open')

    async def test_withdraw_after_preview_rejects_confirmation(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        await self.click('leave', 3)
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interest(row['id'])['status'], 'open')
        # Even join again must not revive an old consent snapshot.
        await self.click('join', 3)
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])

    async def test_cancelling_while_confirmation_checks_access_wins(self):
        await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        entered, resume = asyncio.Event(), asyncio.Event()
        async def paused(*args):
            entered.set()
            await resume.wait()
            return await self.fresh_source(*args)
        self.fresh.side_effect = paused
        confirm = self.interaction()
        task = asyncio.create_task(draft.confirm.callback(confirm))
        await entered.wait()
        cancelled = self.interaction()
        await draft.cancel.callback(cancelled)
        resume.set()
        await task
        cancelled.response.edit_message.assert_awaited_once()
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interest(draft.row['id'])['status'], 'open')

    async def test_two_owner_previews_concurrent_one_conversion(self):
        await self.opened()
        await self.click('join', 3)
        a, b = await self.preview(), await self.preview()
        edits = self.message.edit.await_count
        await asyncio.gather(a.confirm.callback(self.interaction()), b.confirm.callback(self.interaction()))
        self.assertEqual(len(self.book.all()), 1)
        self.assertEqual(self.message.edit.await_count, edits + 1)
        self.channel.send.assert_awaited_once()

    async def test_lost_edit_restarts_reconcile_original_without_formal_side_effects(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        self.message.edit.side_effect = OSError('response lost')
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interest(row['id'])['status'], 'converting')
        await self.reload()
        self.message.edit.side_effect = None
        await self.tick()
        self.assertEqual(len(self.book.all()), 1)
        self.assertEqual(self.book.get(row['id'])['members'], [])
        self.assertIsInstance(self.message.edit.await_args.kwargs['view'], PlanView)
        self.channel.send.assert_awaited_once()
        self.cog.assembly_delivery.tick.assert_not_awaited()

    async def test_successful_edit_lost_disk_commit_recover_same_id(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        with patch.object(self.book, 'finish_interest_plan', side_effect=OSError('disk full')):
            await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.assertIsInstance(self.message.edit.await_args.kwargs['view'], PlanView)
        await self.reload()
        await self.tick()
        self.assertEqual(len(self.book.all()), 1)
        self.assertEqual(self.book.all()[0]['id'], row['id'])
        self.channel.send.assert_awaited_once()

    async def test_midnight_keeps_night_at_four_expires_and_old_clicks_rejected(self):
        row = await self.opened()
        await self.click('join', 3)
        self.now = datetime(2026, 12, 16, 0, 30, tzinfo=HK).timestamp()
        await self.reload()
        self.assertEqual(self.book.interest(row['id'])['status'], 'open')
        self.now = row['expires']
        await self.reload()
        await self.tick()
        expired = self.book.interest(row['id'])
        self.assertEqual(expired['status'], 'expired')
        self.assertEqual(expired['members'], [])
        self.assertTrue(all(b.disabled for b in self.message.edit.await_args.kwargs['view'].children if b.custom_id.startswith('interest:')))
        self.assertFalse(self.message.edit.await_args.kwargs['view'].children[-1].disabled)
        await self.click('join', 4)
        await self.click('time', 2)
        await self.opened()
        self.assertEqual(self.book.all(), [])
        self.channel.send.assert_awaited_once()

    async def test_pending_conversion_expired_start_never_backfills(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        self.message.edit.side_effect = OSError('offline')
        await draft.confirm.callback(self.interaction())
        self.now = draft.data['start']
        await self.reload()
        self.message.edit.side_effect = None
        await self.tick()
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interest(row['id'])['status'], 'expired')
        self.channel.send.assert_awaited_once()

    async def test_wrong_channel_owner_source_author_permission_route_fail_closed(self):
        row = await self.opened()
        for changes in (dict(channel_id=31), dict(guild_id=42), dict(message=N(id=99))):
            await self.click('join', 3, **changes)
            self.assertEqual(self.book.interest(row['id'])['members'], [])
        self.message.author.id = 10
        await self.click('join', 3)
        self.message.author.id = 9
        self.fresh.side_effect = AccessError('denied')
        await self.click('join', 3)
        self.fresh.side_effect = self.fresh_source
        self.allowed.return_value = False
        await self.click('join', 3)
        self.allowed.return_value = True
        self.routes.clear()
        await self.click('join', 3)
        self.assertEqual(self.book.interest(row['id'])['members'], [])
        self.assertEqual(self.book.all(), [])

    async def test_confirmation_ownership_revocation_and_deleted_source(self):
        await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        await draft.confirm.callback(self.interaction(3))
        self.assertEqual(self.book.all(), [])
        self.fresh.side_effect = AccessError('denied')
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.fresh.side_effect = self.fresh_source
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='gone'), 'gone')
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])

    async def test_pending_conversions_share_existing_owner_three_plan_limit(self):
        def existing(prompt):
            # Historical same-evening cards can exist from before discovery was added.
            row, _ = self.book.begin_interest(guild=self.guild.id, channel=30,
                owner=2, prompt=prompt, game='EA SPORTS FC', analytics_test=True)
            self.book.publish_interest(row['id'], self.message.id)
            return self.book.interest(row['id'])
        for offset in range(3):
            row = existing(100 + offset)
            await self.click('join', 3, row=row)
            draft = await self.preview(row=row)
            self.message.edit.side_effect = OSError('response lost')
            await draft.confirm.callback(self.interaction())
            self.message.edit.side_effect = None
        self.assertEqual(self.book.pending_interest_count(self.guild.id, 2), 3)
        with self.assertRaisesRegex(ValueError, '3個'):
            self.book.create(guild=self.guild.id, channel=30, owner=2, game='EA SPORTS FC',
                             mode='', start=self.now+100, party=1, capacity=None)
        row = existing(104)
        await self.click('join', 3, row=row)
        draft = await self.preview(row=row)
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.pending_interest_count(self.guild.id, 2), 3)
        self.assertEqual(self.book.interest(row['id'])['status'], 'open')

    async def test_state_failure_never_accepts_interest_or_sends(self):
        with patch.object(self.book, '_write', side_effect=OSError('disk full')):
            await open_interest(self.cog, self.interaction(), self.channel, prompt_id=100, expires=self.now+600)
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.book.interests(), [])

    async def test_idle_expiry_does_not_copy_write_whole_book(self):
        with patch('features.squad_interest_card_state.copy.deepcopy', side_effect=AssertionError('unnecessary copy')):
            self.book.expire_interests()
        await self.opened()
        with patch('features.squad_interest_card_state.copy.deepcopy', side_effect=AssertionError('unnecessary copy')):
            self.book.expire_interests()

    async def test_corrupt_interest_preserves_original(self):
        await self.opened()
        state = copy.deepcopy(self.book.state)
        state['interests'][next(iter(state['interests']))]['members'] = [2]
        self.path.write_text(json.dumps(state))
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            PlanBook(self.path)
        self.assertEqual(self.path.read_bytes(), before)

    async def test_expired_card_menu_dispatches_after_restart_without_historical_views(self):
        from core.card_navigation import MAIN_MENU_ID
        from cogs.member_entry import MemberEntry
        from discord.ui.view import ViewStore
        row = await self.opened()
        self.now = row['expires']
        await self.reload()
        self.assertFalse(any(isinstance(call.args[0], InterestView) for call in self.bot.add_view.call_args_list))
        await self.tick()
        view = self.message.edit.await_args.kwargs['view']
        self.assertEqual(view.children[-1].custom_id, MAIN_MENU_ID)
        store = ViewStore(MagicMock())
        bot = MagicMock()
        bot.add_view.side_effect = store.add_view
        await MemberEntry(bot).cog_load()
        i = self.interaction(4)
        i.data = {}
        handled = asyncio.Event()
        menu = N(open_main_menu=AsyncMock(side_effect=lambda *_: handled.set()))
        i.client = N(get_cog=lambda name: menu)
        store.dispatch_view(2, MAIN_MENU_ID, i)
        await asyncio.wait_for(handled.wait(), timeout=2)
        menu.open_main_menu.assert_awaited_once_with(i)

    async def test_filtered_storage_query_does_not_copy_finished_receipts(self):
        row = await self.opened()
        self.now = row['expires']
        await self.reload()
        await self.tick()
        with patch('features.squad_interest_card_state.copy.deepcopy', side_effect=AssertionError('copied history')):
            self.assertEqual(self.book.interests(statuses={'open', 'converting'}), [])
            self.assertEqual(self.book.interests(dirty_only=True), [])

    async def test_conversion_crossing_start_during_transport_never_commits_past_plan(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        async def late_edit(**kwargs):
            self.now = draft.data['start']
        self.message.edit.side_effect = late_edit
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.message.edit.side_effect = None
        await self.tick()
        self.assertEqual(self.book.interest(row['id'])['status'], 'expired')
        self.assertEqual(self.book.all(), [])
        self.channel.send.assert_awaited_once()

    async def test_conversion_crossing_cutoff_during_permission_fetch_expires_original(self):
        row = await self.opened()
        await self.click('join', 3)
        draft = await self.preview()
        async def late_fetch(channel_id):
            self.now = row['expires']
            return self.channel
        self.bot.fetch_channel.side_effect = late_fetch
        await draft.confirm.callback(self.interaction())
        self.assertEqual(self.book.all(), [])
        self.assertEqual(self.book.interest(row['id'])['status'], 'expired')
        self.assertIn('意向已截止', self.message.edit.await_args.kwargs['embed'].title)
        self.channel.send.assert_awaited_once()
