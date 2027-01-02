"""Exercise the private command and actual component with synthetic interactions."""
import asyncio
import math
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from cogs.community_levels import CommunityLevels
from core import voice_probe_ipc as ipc
from features.voice_confirmation import _ADMIN_CHANNEL

CONTEXT = ('b'*40, 'a'*40, 'abc', '123.2', 'c'*32)


def frame(phase, nonce):
    return ipc.pair_request(phase, *CONTEXT, nonce*32)


def admin_fixture(probe):
    viewer = NS(id=1, bot=False, guild_permissions=NS(administrator=True, manage_guild=True))
    guild = NS(id=ipc._GUILD, unavailable=False, voice_channels=[], stage_channels=[],
               get_member=lambda uid: viewer if uid == viewer.id else None)
    inter = NS(user=viewer, guild=guild, guild_id=guild.id, channel_id=_ADMIN_CHANNEL,
               response=NS(defer=AsyncMock(), is_done=lambda: False), followup=NS(send=AsyncMock()))
    bot = NS(_voice_probe=probe, is_ready=lambda: True, get_guild=lambda uid: guild)
    cog = CommunityLevels(bot)
    cog.cfg = dict(mode='active', voice_xp=25, voice_interval=300)
    cog.gateway_confirmed = True
    cog.voice_tick = MagicMock()
    cog.voice_tick.is_running.return_value = True
    cog.voice_tick.failed.return_value = False
    cog.voice_tick.get_task.return_value = None
    cog.ledger = NS(voice_totals=lambda *args: {})
    return cog, inter


async def report(cog, inter):
    await cog.voice_check.callback(cog, inter, 1)
    reply = inter.followup.send.call_args
    assert reply.kwargs['ephemeral'] and not reply.kwargs['allowed_mentions'].to_dict()['parse']
    return reply.kwargs.get('view')


class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.rev = 1
        self.probe = ipc._Probe(AsyncMock(return_value=0), 'a'*40, 'abc', lambda: self.rev)
        self.cog, self.inter = admin_fixture(self.probe)
        self.assertEqual(await self.probe.sample(frame('preflight', 'd')), 0)

    async def arm(self):
        self.wait = asyncio.create_task(self.probe.sample(frame('manual', 'e')))
        await asyncio.sleep(0)
        self.assertIsNotNone(self.probe.pending_manual())
        self.addCleanup(self.wait.cancel)

    async def test_actual_private_confirmation_single_use(self):
        self.assertIsNone(await report(self.cog, self.inter))
        await self.arm()
        view = await report(self.cog, self.inter)
        self.assertIn('123.2', view.prompt)
        self.assertIn('b'*12, view.prompt)
        self.assertNotIn(CONTEXT[-1], view.prompt)
        self.assertFalse(self.wait.done())
        await asyncio.gather(*(view.children[0].callback(self.inter) for _ in range(2)))
        self.assertEqual(await self.wait, 0)
        self.assertEqual(sum('已記錄' in x.args[0] for x in self.inter.followup.send.call_args_list), 1)
        self.assertEqual(await self.probe.sample(frame('after-backup', 'f')), 0)
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))
        self.assertEqual(self.probe.read_count.await_count, 3)
        await asyncio.wait_for(view._expiry, 1)
        self.assertTrue(view.children[0].disabled)
        self.inter.followup.send.return_value.edit.assert_awaited_once()

    async def test_delayed_delivery_disables_only_original_without_accepting(self):
        await self.arm()
        message = self.inter.followup.send.return_value
        with patch('features.voice_confirmation.monotonic', wraps=ipc.monotonic) as clock:
            async def late(*args, **kwargs):
                self.assertTrue(kwargs['wait'])
                self.assertIn(':R>', args[0])
                clock.return_value = kwargs['view'].deadline - 59
                return message
            self.inter.followup.send.side_effect = late
            view = await report(self.cog, self.inter)
            await asyncio.wait_for(view._expiry, 1)
            self.assertTrue(view.children[0].disabled)
            self.assertFalse(view.current(self.inter))
            message.edit.assert_awaited_once()
            self.assertIs(message.edit.call_args.kwargs['view'], view)
            self.assertEqual(view.children[0].label, '本輪按鈕已失效，請以發布結果為準')
            self.assertFalse(message.edit.call_args.kwargs['allowed_mentions'].to_dict()['parse'])
            self.assertEqual(self.inter.followup.send.await_count, 1)
            self.assertFalse(self.wait.done())
            self.assertFalse(self.probe.manual.answer.done())

    async def test_cancelled_report_edit_error_never_resends(self):
        await self.arm()
        message = self.inter.followup.send.return_value
        message.edit.side_effect = OSError('synthetic disconnect')
        view = await report(self.cog, self.inter)
        self.wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.wait
        with self.assertLogs('features.voice_confirmation', level='WARNING'):
            await asyncio.wait_for(view._expiry, 1)
        self.assertTrue(view.children[0].disabled)
        message.edit.assert_awaited_once()
        self.assertEqual(self.inter.followup.send.await_count, 1)
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))

    async def test_private_display_deadline_is_earliest_live_limit(self):
        await self.arm()
        item = self.probe.pending_manual()
        item.opened = ipc.monotonic() - ipc.MANUAL_WAIT + 4
        item.first = ipc.monotonic() - ipc.PAIR_WINDOW + 2
        view = await report(self.cog, self.inter)
        self.assertIsNone(view)
        self.assertFalse(self.wait.done())

    async def test_lost_click_acknowledgement_does_not_confirm_or_resend(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        self.inter.response.defer.side_effect = TimeoutError('synthetic disconnect')
        with self.assertLogs('features.voice_confirmation', level='WARNING') as logs:
            await view.children[0].callback(self.inter)
        self.assertIn('acknowledgement unavailable', logs.output[0])
        self.assertNotIn('synthetic disconnect', logs.output[0])
        self.assertFalse(self.wait.done())
        self.assertFalse(self.probe.manual.answer.done())
        self.assertEqual(self.inter.followup.send.await_count, 1)

    async def test_wrong_scope_and_no_confirmation_on_report_alone(self):
        await self.arm()
        cog, inter = self.cog, self.inter
        for obj, field, value in [(inter, 'channel_id', 123), (inter.user, 'bot', True),
                                  (inter.user.guild_permissions, 'administrator', False),
                                  (cog.voice_tick.failed, 'return_value', True),
                                  (cog.voice_tick.is_running, 'return_value', False),
                                  (cog, 'gateway_confirmed', False), (cog.bot, '_voice_probe', None)]:
            with self.subTest(field=field), patch.object(obj, field, value):
                self.assertIsNone(await report(cog, inter))
        inter.guild.stage_channels.append(NS(permissions_for=lambda _: NS(view_channel=False)))
        self.assertIsNone(await report(cog, inter))
        self.assertFalse(self.wait.done())

    async def test_stale_permission_wrong_actor_or_gateway_change_during_click(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        click = view.children[0].callback
        for obj, field, value in [(self.inter, 'user', NS(id=2)),
                                  (self.inter.user.guild_permissions, 'administrator', False),
                                  (self.inter, 'channel_id', 123), (self.inter, 'guild_id', 2),
                                  (view, 'observed', view.observed - ipc.MANUAL_FRESH),
                                  (self.cog.bot, '_voice_probe', None)]:
            with self.subTest(field=field), patch.object(obj, field, value):
                await click(self.inter)
                self.assertFalse(self.wait.done())
        async def changed(**kwargs):
            self.rev += 1
        self.inter.response.defer.side_effect = changed
        await click(self.inter)
        self.assertFalse(self.wait.done())
        self.assertIsNone(self.probe.pending_manual())

    async def test_no_click_expires_and_burns_pair(self):
        with patch.object(ipc, 'MANUAL_WAIT', .025):
            with self.assertRaises(TimeoutError):
                await self.probe.sample(frame('manual', 'e'))
        self.assertIsNone(self.probe.pending_manual())
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))

    async def test_accepted_report_expires_before_final_observation(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        await view.children[0].callback(self.inter)
        self.assertEqual(await self.wait, 0)
        with patch.object(ipc, 'monotonic', return_value=view.observed + ipc.MANUAL_FRESH):
            self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))

    async def test_wrong_attempt_burns_pair(self):
        fields = list(CONTEXT)
        fields[3] = '123.1'
        self.assertIsNone(await self.probe.sample(ipc.pair_request('manual', *fields, 'e'*32)))
        self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))

    async def test_before_arm_and_cancel_cannot_confirm_next_attempt(self):
        async def arm_during_defer(**kwargs):
            await self.arm()
        self.inter.response.defer.side_effect = arm_during_defer
        self.assertIsNone(await report(self.cog, self.inter))
        self.inter.response.defer.side_effect = None
        old = await report(self.cog, self.inter)
        self.wait.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.wait
        fields = list(CONTEXT)
        fields[3] = '124.1'
        await self.probe.sample(ipc.pair_request('preflight', *fields, 'd'*32))
        second = asyncio.create_task(self.probe.sample(ipc.pair_request('manual', *fields, 'e'*32)))
        self.addCleanup(second.cancel)
        await asyncio.sleep(0)
        await old.children[0].callback(self.inter)
        self.assertIsNotNone(self.probe.pending_manual())
        self.assertFalse(second.done())

    async def test_both_prior_challenges_are_spent(self):
        for nonce in ('d', 'e'):
            probe = ipc._Probe(AsyncMock(return_value=0), 'a'*40, 'abc', lambda: 1)
            await probe.sample(frame('preflight', 'd'))
            wait = asyncio.create_task(probe.sample(frame('manual', 'e')))
            await asyncio.sleep(0)
            item = probe.pending_manual()
            self.assertTrue(probe.confirm_manual(item, item.opened))
            self.assertEqual(await wait, 0)
            self.assertIsNone(await probe.sample(frame('after-backup', nonce)))
            self.assertIsNone(await probe.sample(frame('after-backup', 'f')))

    async def test_dont_show_release_details_after_ledger_await(self):
        await self.arm()
        perms = self.inter.user.guild_permissions
        self.assertIsNotNone(await report(self.cog, self.inter))
        for case in ('revoked', 'probe', 'expired', 'revision'):
            def mutate(*args):
                if case == 'revoked':
                    perms.administrator = False
                elif case == 'probe':
                    self.cog.bot._voice_probe = None
                elif case == 'expired':
                    clock.return_value = self.probe.manual.opened + 20
                else:
                    self.rev += 1
                return {}
            self.cog.ledger.voice_totals = mutate
            with patch('features.voice_confirmation.monotonic', wraps=ipc.monotonic) as clock:
                self.assertIsNone(await report(self.cog, self.inter))
            self.assertNotIn('123.2', self.inter.followup.send.call_args.args[0])
            perms.administrator = True
            self.cog.bot._voice_probe = self.probe

    async def test_reserve_entire_final_transport_before_accepting_evidence(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        with patch.object(ipc, 'monotonic', return_value=view.observed + 12):
            self.assertFalse(self.probe.confirm_manual(view.item, view.observed))
        await view.children[0].callback(self.inter)
        self.assertEqual(await self.wait, 0)
        with patch.object(ipc, 'monotonic', return_value=self.probe.confirmed + 10):
            self.assertIsNone(await self.probe.sample(frame('after-backup', 'f')))
        self.assertEqual(self.probe.read_count.await_count, 2)

    async def test_fractional_confirmation_deadline(self):
        # Subtracting these timestamps rounds the elapsed time below ten.
        observed = 23.3
        deadline = observed + 10
        before = math.nextafter(deadline, -math.inf)
        after = math.nextafter(deadline, math.inf)
        for start, expected in ((before, 0), (deadline, None), (after, None)):
            with (self.subTest(start=start),
                  patch.object(ipc, 'monotonic', return_value=observed) as clock,
                  patch('cogs.community_levels.time', monotonic=clock),
                  patch('features.voice_confirmation.monotonic', clock)):
                probe = ipc._Probe(AsyncMock(return_value=0), 'a'*40, 'abc', lambda: 1)
                cog, inter = admin_fixture(probe)
                self.assertEqual(await probe.sample(frame('preflight', 'd')), 0)
                wait = asyncio.create_task(probe.sample(frame('manual', 'e')))
                self.addCleanup(wait.cancel)
                await asyncio.sleep(0)
                view = await report(cog, inter)
                self.assertEqual(view.observed, observed)
                await view.children[0].callback(inter)
                self.assertEqual(await asyncio.wait_for(wait, 2), 0)
                clock.return_value = start
                self.assertEqual(await probe.sample(frame('after-backup', 'f')), expected)
                self.assertIsNone(await probe.sample(frame('after-backup', '1')))
                self.assertEqual(probe.read_count.await_count, 3 if expected == 0 else 2)

    async def test_full_minute_click_then_fresh_count_and_final_sample(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        self.assertGreaterEqual(view.deadline - ipc.monotonic(), 60)
        stamp = view.observed + 61
        with (patch.object(ipc, 'monotonic', return_value=stamp),
              patch('features.voice_confirmation.monotonic', return_value=stamp)):
            await view.children[0].callback(self.inter)
            self.assertEqual(await self.wait, 0)
            self.assertEqual(self.probe.confirmed, stamp)
            self.assertEqual(await self.probe.sample(frame('after-backup','f')), 0)
            self.assertEqual(self.probe.read_count.await_count, 3)

    async def test_unknown_recheck_consumes_even_with_two_views(self):
        await self.arm()
        views = [await report(self.cog, self.inter) for _ in range(2)]
        self.probe.read_count.return_value = None
        await asyncio.gather(*(v.children[0].callback(self.inter) for v in views))
        self.assertIsNone(await self.wait)
        self.assertEqual(self.probe.read_count.await_count, 2)
        self.assertIsNone(await self.probe.sample(frame('after-backup','f')))

    async def test_revision_changed_during_recheck(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        async def change():
            self.rev += 1
            return 0
        self.probe.read_count.side_effect = change
        await view.children[0].callback(self.inter)
        self.assertIsNone(await self.wait)
        self.assertIsNone(self.probe.confirmed)

    async def test_click_deadline_is_exclusive(self):
        await self.arm()
        view = await report(self.cog, self.inter)
        with patch('features.voice_confirmation.monotonic', return_value=view.deadline):
            await view.children[0].callback(self.inter)
        self.assertFalse(self.wait.done())
        self.assertEqual(self.probe.read_count.await_count, 1)

    async def test_full_click_window_excludes_ack_and_fresh_recheck(self):
        await self.arm()
        with (patch.object(ipc, 'monotonic', return_value=ipc.monotonic()) as clock,
              patch('features.voice_confirmation.monotonic', clock),
              patch('cogs.community_levels.time', monotonic=clock)):
            message = self.inter.followup.send.return_value

            async def deliver(*args, **kwargs):
                if 'view' in kwargs:
                    clock.return_value = kwargs['view'].deadline - 60.5
                return message

            async def acknowledge(**kwargs):
                clock.return_value += 1.6

            async def fresh():
                clock.return_value += 2
                return 0

            self.inter.followup.send.side_effect = deliver
            view = await report(self.cog, self.inter)
            clock.return_value += 59
            self.inter.response.defer.side_effect = acknowledge
            self.probe.read_count.side_effect = fresh
            await view.children[0].callback(self.inter)
            self.assertGreater(clock.return_value, view.deadline)
            self.assertEqual(await self.wait, 0)
            self.assertEqual(self.probe.confirmed, clock.return_value - 2)
            self.assertEqual(await self.probe.sample(frame('after-backup', 'f')), 0)
