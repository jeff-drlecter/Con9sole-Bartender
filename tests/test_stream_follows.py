"""Synthetic Twitch broadcasts and Discord interactions. No network or member data."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as N
from unittest.mock import AsyncMock, MagicMock, patch

import discord

import config
from cogs.stream_alerts import StreamAlerts, TwitchAPI
from core.twitch_alerts import AlertStore
from features import stream_follows as ui
from features.stream_center import CenterPanel

GUILD = config.GUILD_ID


def live(login='alice', tid='42', sid='101', when='2025-06-01T10:00:00Z'):
    return dict(user_login=login, user_id=tid, id=sid, started_at=when, title='Test @everyone')


class Follows(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dm_policy = patch.object(ui, 'OPENING_DMS_ENABLED', True)
        self.dm_policy.start()
        self.addCleanup(self.dm_policy.stop)
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / 'test.sqlite3'
        self.guild = N(id=GUILD, fetch_roles=AsyncMock(return_value=[]))
        self.people = {uid: N(id=uid, guild=self.guild, bot=False, send=AsyncMock(),
                              joined_at=datetime(2023, 1, 1, tzinfo=timezone.utc)) for uid in (1, 2, 3)}
        self.guild.fetch_member = AsyncMock(side_effect=self.people.get)
        self.bot = N(user=N(id=900), get_guild=lambda _: self.guild,
                     get_channel=lambda _: self.channel, get_cog=lambda _: self.cog)
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.guild, self.channel.id = self.guild, 112
        self.channel.permissions_for.return_value = N(view_channel=True, read_message_history=True)
        self.guild.fetch_channel = AsyncMock(return_value=self.channel)
        self.messages = {}
        self.channel.send = AsyncMock(side_effect=self.post)
        self.channel.fetch_message = AsyncMock(side_effect=self.messages.__getitem__)
        self.restart()
        self.cog.store.add('alice', 'member')
        self.cog.store.add('bob', 'partner')
        self.cog.store.state.update(enabled=True, member_ping=True)
        for entry in self.entries.values():
            entry['initialized'] = True
        self.cog.store.save()

    def restart(self):
        self.cog = StreamAlerts(self.bot)
        self.cog.store = AlertStore(self.path)
        self.entries = self.cog.store.state['entries']
        self.cog.api = N(streams=AsyncMock(), requests=1, get=AsyncMock(return_value={'data': []}))
        self.cog.channel = lambda group: self.channel
        self.db = self.cog.store.follows

    async def post(self, **kwargs):
        message = N(id=1000 + len(self.messages), embeds=[kwargs['embed']], author=self.bot.user, edit=AsyncMock())
        self.messages[message.id] = message
        return message

    async def tick(self, *streams):
        for e in self.entries.values():
            e['last_check'] = 0
        self.cog.api.streams.return_value = {s['user_login']: s for s in streams}
        await self.cog.poll.coro(self.cog)

    def click(self, uid=1, mid=1000):
        response = N(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock())
        response.is_done = lambda: response.defer.called
        return N(guild=self.guild, guild_id=GUILD, channel_id=self.channel.id, user=self.people[uid],
                 message=self.messages[mid], client=self.bot, response=response, followup=N(send=AsyncMock()))

    async def toggle(self, uid=1, mid=1000, *, on=True):
        i = self.click(uid, mid)
        controls = ui.StreamButtons()
        self.assertTrue(controls.is_persistent())
        await (controls.subscribe if on else controls.cancel).callback(i)
        sent = i.followup.send.call_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertEqual(sent.kwargs['allowed_mentions'].to_dict()['parse'], [])
        return sent.args[0]

    def follow(self, uid=1, tid='42', login='alice'):
        with patch('core.stream_subscriptions.time.time', return_value=1700000000):
            self.db.follow(GUILD, tid, uid, login)

    async def test_cross_login_identity_conflict_aborts_before_reclassifying_or_sending(self):
        import time
        self.entries['alice'].update(group='partner', twitch_id='42', identity_check=time.time())
        self.cog.store.save()
        self.cog.api = TwitchAPI(None, 'client', 'secret')
        first = dict(live(), user_name='家用夠の Alice')
        for tid, sid in [('42', '101'), ('42', '102'), ('43', '101')]:
            with self.subTest(tid=tid, sid=sid):
                self.cog.api.get = AsyncMock(side_effect=[
                    {'data': [first], 'pagination': {'cursor': 'next'}},
                    {'data': [dict(live('bob', tid, sid), user_name='Bob')]}])
                with patch('cogs.stream_alerts.asyncio.sleep', new_callable=AsyncMock):
                    await self.cog.poll.coro(self.cog)
                self.assertEqual(self.cog.api.get.await_count, 2)
                self.assertIn('RuntimeError', self.cog.last_error)
                self.channel.send.assert_not_awaited()
                self.assertEqual(self.entries['alice']['group'], 'partner')
        self.restart()
        self.assertEqual(self.entries['alice']['group'], 'partner')
        self.assertFalse(any(entry.get('message_id') for entry in self.entries.values()))

    async def test_conflicting_daily_profile_and_stream_never_redirect_a_new_card(self):
        partner = MagicMock(spec=discord.TextChannel)
        partner.guild, partner.id = self.guild, 113
        partner.send = AsyncMock(side_effect=self.post)
        self.entries['alice'].update(twitch_id='42')
        self.entries['bob'].update(twitch_id='43')
        self.cog.channel = lambda group: self.channel if group == 'member' else partner
        self.cog.api.get.return_value = {'data': [
            dict(login='alice', id='42', display_name='家用夠の Alice'),
            dict(login='bob', id='43', display_name='Bob')]}
        await self.tick(dict(live(), user_name='Alice'),
                        dict(live('bob', '43', '102'), user_name='家用夠の Bob'))
        self.cog.api.get.assert_awaited_once()
        self.cog.api.streams.assert_awaited_once()
        self.channel.send.assert_awaited_once()
        partner.send.assert_awaited_once()
        self.restart()
        for login, group, channel in [('alice', 'member', self.channel.id), ('bob', 'partner', partner.id)]:
            self.assertEqual(self.entries[login]['group'], group)
            self.assertEqual(self.entries[login]['message_channel'], channel)
        await self.tick(dict(live(), user_name='家用夠の Alice'), dict(live('bob', '43', '102'), user_name='Bob'))
        self.channel.send.assert_awaited_once()
        partner.send.assert_awaited_once()

    async def test_poll_reclassifies_without_moving_current_card_or_notifying_twice(self):
        import time
        other = MagicMock(spec=discord.TextChannel)
        other.id, other.guild = 113, self.guild
        other.send = AsyncMock(side_effect=self.post)
        other.fetch_message = AsyncMock(side_effect=self.messages.__getitem__)
        other.permissions_for.return_value = N(view_channel=True, read_message_history=True)
        self.guild.fetch_channel.side_effect = {112: self.channel, 113: other}.__getitem__
        self.bot.get_channel = self.guild.fetch_channel.side_effect
        self.entries['alice'].update(twitch_id='42', identity_check=time.time())
        self.follow()
        self.cog.channel = lambda group: self.channel if group == 'member' else other
        stream = dict(live(), user_name='家用夠の 小晴')
        await self.tick(stream)
        self.channel.send.assert_awaited_once()
        self.people[1].send.assert_awaited_once()
        await self.tick(dict(stream, user_name='小晴'))
        self.assertEqual(self.entries['alice']['group'], 'partner')
        self.assertEqual(self.entries['alice']['message_channel'], self.channel.id)
        self.assertEqual(self.entries['alice']['message_id'], 1000)
        self.cog.api.get.assert_not_awaited()
        self.restart()
        self.cog.channel = lambda group: self.channel if group == 'member' else other
        await self.tick(dict(stream, user_name=''))
        await self.tick(dict(stream, user_name='小晴'))
        self.assertEqual(self.entries['alice']['group'], 'partner')
        self.channel.send.assert_awaited_once()
        other.send.assert_not_awaited()
        self.messages[1000].edit.assert_not_awaited()
        self.people[1].send.assert_awaited_once()
        await self.tick()
        self.messages[1000].edit.assert_awaited_once()
        self.cog.api.get.assert_awaited_once()  # Existing optional VOD request only.
        await self.tick(dict(stream, user_name='小晴', id='102'))
        other.send.assert_awaited_once()
        self.assertTrue(other.send.await_args.kwargs['silent'])
        self.assertEqual(self.entries['alice']['message_channel'], other.id)
        await self.tick(dict(stream, id='102'))
        self.assertEqual(self.entries['alice']['group'], 'member')
        self.assertEqual(self.entries['alice']['message_channel'], other.id)
        self.assertEqual(self.people[1].send.await_count, 2)
        self.people[2].send.assert_not_awaited()

    async def test_silent_cards_old_flag_never_pings_and_only_right_subscribers_get_one_dm(self):
        self.follow()
        self.follow(2, '43', 'bob')
        streams = [live(), live('bob', '43', '102')]
        await self.tick(*streams)
        self.assertEqual(self.channel.send.await_count, 2)
        for call in self.channel.send.await_args_list:
            self.assertEqual(call.kwargs['embed'].footer.text.splitlines()[0],
                             '💡 也有 Twitch 頻道？按「自薦開台」申請宣傳。')
            self.assertTrue(call.kwargs['silent'])
            self.assertEqual(call.kwargs['content'], '')
            self.assertEqual(call.kwargs['allowed_mentions'].to_dict()['parse'], [])
            self.assertEqual([x.label for x in call.kwargs['view'].children],
                             ['訂閱開台私訊', '取消訂閱', '自薦開台', '同遊戲約局', '觀看直播'])
        await self.tick(*streams)
        self.restart()
        self.assertFalse(self.cog.store.state['member_ping'])
        await self.tick(*streams)
        await self.tick()
        for msg in self.messages.values():
            footer = msg.edit.await_args.kwargs['embed'].footer.text
            self.assertEqual(footer.splitlines()[0], ui.PROMO_HINT)
            self.assertTrue(footer.endswith(' • 已收台'))
            self.assertEqual(len(msg.edit.await_args.kwargs['view'].children), 4)
        await self.tick(*streams)
        self.assertEqual(self.channel.send.await_count, 2)
        for uid, login in ((1, 'alice'), (2, 'bob')):
            self.people[uid].send.assert_awaited_once()
            sent = self.people[uid].send.call_args
            self.assertIn(login, sent.args[0])
            self.assertEqual(sent.kwargs['allowed_mentions'].to_dict()['parse'], [])
        self.people[3].send.assert_not_awaited()
        await self.tick(live(sid='103'))
        self.assertEqual(self.people[1].send.await_count, 2)
        self.people[2].send.assert_awaited_once()

    async def test_default_policy_keeps_cards_without_delivering_or_creating_dm_subscriptions(self):
        self.follow()
        batch = await self.cog.send_live('alice', self.entries['alice'], live())
        self.assertIsNotNone(batch)
        self.dm_policy.stop()
        await ui.deliver(self.cog, batch)

        streams = [live(sid='103'), live('bob', '43', '102')]
        await self.tick(*streams)
        await self.tick(*streams)
        self.assertEqual(self.channel.send.await_count, 3)
        for call in self.channel.send.await_args_list[1:]:
            self.assertTrue(call.kwargs['silent'])
            self.assertEqual([button.label for button in call.kwargs['view'].children],
                             ['自薦開台', '同遊戲約局', '觀看直播'])
        for member in self.people.values():
            member.send.assert_not_awaited()
        self.assertEqual(self.db.card(GUILD, self.channel.id, 1001), ('42', 'alice', '103'))
        self.assertIn('Twitch', await self.toggle(uid=2, mid=1000))
        self.assertFalse(self.db.mine(GUILD, 2))
        self.assertIn('已取消訂閱', await self.toggle(mid=1000, on=False))

    async def test_live_hint_preserves_strict_source_and_pending_recovery_for_old_and_new_cards(self):
        await self.tick(live())
        message = self.messages[1000]
        pending = dict(stream=live(), reserved_at=1700000000)
        marker = 'Twitch • alice • stream:101'
        async def history(**kwargs):
            yield message
        self.channel.history = history
        for footer, valid in [(message.embeds[0].footer.text, True), (marker, True),
                              (ui.card_footer('alice', '101', ended=True), True),
                              (ui.card_footer('alice', '102', ended=True), False),
                              (ui.card_footer('bob', '101', ended=True), False),
                              (marker + ' • 已收台', False),
                              (marker + '1', False), ('unrelated\n' + marker, False), (None, False)]:
            with self.subTest(footer=footer):
                message.embeds[0].set_footer(text=footer)
                self.assertEqual(ui.matches(message, self.bot.user.id, 'alice', '101'), valid)
                recovered = await self.cog.recover_pending(self.channel, 'alice', pending)
                self.assertIs(recovered, message if valid else None)

    async def test_restart_recovers_missing_receipts_for_both_zone_and_legacy_cards(self):
        formats = ((None, False), (ui.LEGACY_HINT, False), (ui.ZONE_LIVE_HINT, False),
                   (ui.LEGACY_HINT, True), (ui.ZONE_ENDED_HINT, True),
                   (ui.PROMO_HINT, False), (ui.PROMO_HINT, True))
        for n, (hint, ended) in enumerate(formats):
            sid = str(200 + n)
            stream = live(sid=sid)
            marker = f'Twitch • alice • stream:{sid}'
            footer = f'{hint}\n{marker}' if hint else marker
            if ended:
                footer += ' • 已收台'
            with self.subTest(footer=footer):
                self.entries['alice']['pending'] = dict(channel=112, stream=stream, reserved_at=1)
                self.cog.store.save()
                self.restart()
                self.assertIsNone(self.db.previous(GUILD, stream))
                async def history(**kwargs):
                    for author, text in ((12, footer), (900, footer.replace('alice', 'bob')),
                                         (900, footer.replace(sid, sid + '1')), (900, 'extra\n' + footer),
                                         (900, footer)):
                        yield N(id=2000 + n if author == 900 and text == footer else 99,
                                author=N(id=author), embeds=[discord.Embed().set_footer(text=text)])
                self.channel.history = history
                await self.cog.send_live('alice', self.entries['alice'], stream)
                self.restart()
                self.assertEqual(self.entries['alice']['message_id'], 2000 + n)
                self.assertIsNone(self.entries['alice']['pending'])
                self.assertEqual(self.db.previous(GUILD, stream), (112, 2000 + n, 'alice'))
                self.channel.send.assert_not_awaited()
        for member in self.people.values():
            member.send.assert_not_awaited()

    async def test_card_consent_idempotent_private_and_not_retroactive(self):
        await self.tick(live())
        self.assertIn('已訂閱', await self.toggle())
        self.restart()
        self.assertIn('你已訂閱', await self.toggle())
        self.assertEqual(self.db.mine(GUILD, 1), [('42', 'alice')])
        self.assertEqual(self.db.mine(GUILD, 2), [])
        await self.tick(live(sid='102'))  # Already started when the viewer subscribed.
        self.people[1].send.assert_not_awaited()
        self.assertIn('已取消', await self.toggle(on=False))
        self.assertIn('沒有訂閱', await self.toggle(on=False))
        self.assertFalse(self.db.mine(GUILD, 1))

    async def test_missing_card_or_lost_access_member_can_still_cancel_in_center(self):
        await self.tick(live())
        self.channel.permissions_for.return_value = N(view_channel=False, read_message_history=True)
        await self.toggle()
        self.assertFalse(self.db.mine(GUILD, 1))
        self.follow()
        await self.tick(live(sid='102'))
        self.people[1].send.assert_not_awaited()
        i = self.click()
        await CenterPanel().subscriptions.callback(i)
        sent = i.followup.send.call_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertIn('狀態未能核實', sent.args[0])
        self.assertNotIn('直播中', sent.args[0])
        select = sent.kwargs['view'].children[0]
        select._values = ['42']
        await select.callback(self.click(2))
        self.assertTrue(self.db.mine(GUILD, 1))
        await select.callback(self.click())
        self.assertFalse(self.db.mine(GUILD, 1))

    async def test_wrong_member_channel_or_message_never_subscribes_or_receives(self):
        await self.tick(live())
        self.guild.fetch_member.side_effect = lambda _: self.people[2]
        await self.toggle()
        self.assertFalse(self.db.mine(GUILD, 1))
        self.follow()
        await self.tick(live(sid='102'))
        self.guild.fetch_member.side_effect = self.people.get
        wrong = MagicMock(spec=discord.TextChannel, id=999, guild=self.guild)
        wrong.permissions_for = self.channel.permissions_for
        wrong.fetch_message = self.channel.fetch_message
        self.guild.fetch_channel.return_value = wrong
        await self.tick(live(sid='103'))
        self.guild.fetch_channel.return_value = self.channel
        self.channel.fetch_message.side_effect = lambda mid: N(**{**vars(self.messages[mid]), 'id': 999})
        await self.tick(live(sid='104'))
        self.people[1].send.assert_not_awaited()
        self.people[2].send.assert_not_awaited()

    async def test_reused_login_options_disambiguate_and_cancel_by_id(self):
        await self.tick(live())
        self.follow()
        self.follow(tid='44')
        i = self.click()
        await CenterPanel().subscriptions.callback(i)
        select = i.followup.send.call_args.kwargs['view'].children[0]
        self.assertEqual([o.description for o in select.options], ['Twitch ID · 42', 'Twitch ID · 44'])
        summary = i.followup.send.call_args.args[0]
        self.assertIn('(ID 42) · 🔴 直播中', summary)
        self.assertIn('(ID 44) · 狀態未能核實', summary)
        select._values = ['42']
        await select.callback(self.click())
        self.assertEqual(self.db.mine(GUILD, 1), [('44', 'alice')])

    async def test_replacement_account_forged_source_and_member_departure(self):
        await self.tick(live())
        self.messages[1000].author = N(id=911)
        await self.toggle()
        self.assertFalse(self.db.mine(GUILD, 1))
        self.messages[1000].author = self.bot.user
        self.follow()
        await self.tick(live(tid='44', sid='202'))
        await self.toggle(2)
        self.assertFalse(self.db.mine(GUILD, 2))
        self.people[1].send.assert_not_awaited()
        await self.cog.on_member_remove(self.people[1])
        self.restart()
        self.assertFalse(self.db.mine(GUILD, 1))

    async def test_cancellation_between_reservation_and_dm_and_replayed_worker(self):
        self.follow()
        self.follow(2)
        batch = await self.cog.send_live('alice', self.entries['alice'], live())
        async def during_check(mid):
            self.db.remove(GUILD, 1, '42')
            return self.messages[mid]
        self.channel.fetch_message.side_effect = during_check
        self.people[2].send.side_effect = TimeoutError()
        await asyncio.gather(ui.deliver(self.cog, batch), ui.deliver(self.cog, batch))
        self.restart()
        await ui.deliver(self.cog, batch)
        self.people[1].send.assert_not_awaited()
        self.people[2].send.assert_awaited_once()
        self.channel.send.assert_awaited_once()

    async def test_baseline_recovery_and_no_rejoin_inheritance(self):
        self.follow()
        self.entries['alice']['initialized'] = False
        await self.tick(live())
        await self.tick()
        await self.tick(live())
        self.channel.send.assert_not_awaited()
        stream = live(sid='102')
        self.entries['alice']['pending'] = dict(channel=112, stream=stream, reserved_at=1)
        self.cog.recover_pending = AsyncMock(return_value=None)
        await self.tick(stream)
        self.channel.send.assert_awaited_once()
        self.people[1].joined_at = datetime(2024, 1, 1, tzinfo=timezone.utc)
        await self.tick(live(sid='103'))
        self.people[1].send.assert_not_awaited()

    async def test_inconsistent_twitch_results_fail_closed(self):
        api = TwitchAPI(None, 'client', 'secret')
        for data in ([live(tid='')], [live(), live(tid='45')], [live(), live(sid='222')]):
            api.get = AsyncMock(return_value={'data': data})
            with self.assertRaises(RuntimeError):
                await api.streams(['alice'])

    async def test_crash_after_card_claim_does_not_resend_or_replay_direct_messages(self):
        self.follow()
        await self.tick(live())
        e = self.entries['alice']
        e.update(stream_id=None, message_id=None, message_channel=None,
                 pending=dict(channel=112, stream=live(), reserved_at=1))
        self.cog.store.save()
        self.restart()
        await self.tick(live())
        self.channel.send.assert_awaited_once()
        self.people[1].send.assert_awaited_once()
        self.assertEqual(self.entries['alice']['message_id'], 1000)
        self.assertIsNone(self.entries['alice']['pending'])

    async def test_rejoin_requires_new_consent_and_repeated_click_does_not_duplicate(self):
        self.follow()
        self.people[1].joined_at = datetime(2024, 1, 1, tzinfo=timezone.utc)
        await self.tick(live())
        self.people[1].send.assert_not_awaited()
        i = self.click()
        await CenterPanel().subscriptions.callback(i)
        self.assertIn('未有訂閱', i.response.send_message.call_args.args[0])
        self.assertFalse(self.db.mine(GUILD, 1))
        with patch('core.stream_subscriptions.time.time', return_value=1750000000):
            self.assertIn('已訂閱', await self.toggle())
            self.assertIn('你已訂閱', await self.toggle())
        await self.tick(live(sid='104', when='2025-12-01T10:00:00Z'))
        self.people[1].send.assert_awaited_once()

    async def test_deleted_card_on_disconnect_is_not_reposted(self):
        self.follow()
        await self.tick(live())
        await self.tick()
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='gone'), 'gone')
        await self.tick(live())
        self.channel.send.assert_awaited_once()
        self.people[1].send.assert_awaited_once()

    async def test_zone_ended_card_direct_application_survives_restart_without_live_actions(self):
        self.dm_policy.stop()
        streams = [live(), live('bob', '43', '102')]
        await self.tick(*streams)
        self.assertEqual(len(self.messages), 2)
        for mid, sent in zip(self.messages, self.channel.send.await_args_list, strict=True):
            control = sent.kwargs['view'].children[0]
            self.assertEqual((control.label, control.custom_id), ('自薦開台', 'stream:live:apply'))
            self.assertIn('按「自薦開台」申請宣傳', sent.kwargs['embed'].footer.text)
            i = self.click(uid=2, mid=mid)
            await control.callback(i)
            self.assertEqual(i.response.send_modal.await_args.args[0].uid, 2)
            self.messages[mid].edit.assert_not_awaited()
        await self.tick()
        self.restart()
        panel = CenterPanel()
        self.assertTrue(panel.is_persistent())
        self.assertNotIn(panel.apply.custom_id, [b.custom_id for b in ui.StreamButtons().children])
        for mid, message in self.messages.items():
            updated = message.edit.await_args.kwargs
            self.assertNotIn('社群資訊', str(updated['embed'].to_dict()))
            self.assertIn('按「自薦開台」申請宣傳', updated['embed'].footer.text)
            message.embeds = [updated['embed']]
            children = updated['view'].children
            self.assertEqual([b.label for b in children], ['自薦開台', '前往頻道'])
            self.assertEqual(children[0].custom_id, panel.apply.custom_id)
            for button in (children[0], panel.apply):
                i = self.click(uid=2, mid=mid)
                await button.callback(i)
                modal = i.response.send_modal.await_args.args[0]
                self.assertIsInstance(modal, ui.center.Application)
                self.assertEqual(modal.uid, 2)
                i.response.send_message.assert_not_awaited()
            message.edit.assert_awaited_once()
        self.assertNotIn('applications', self.cog.store.state)
        self.assertEqual(self.channel.send.await_count, 2)
        for person in self.people.values():
            person.send.assert_not_awaited()
        await self.tick(*streams)
        self.assertEqual(self.channel.send.await_count, 2)
        for message in self.messages.values():
            self.assertEqual(message.edit.await_count, 2)
            self.assertIn('自薦開台', message.edit.await_args.kwargs['embed'].footer.text)

    async def test_legacy_live_card_still_opens_private_application_but_ended_does_not(self):
        await self.tick(live())
        self.restart()
        embed = self.messages[1000].embeds[0]
        old = '💡 想自薦開台？/menu → 社群資訊 → 直播中心 → 申請加入\nTwitch • alice • stream:101'
        for footer in (old, old + ' • 已收台', 'Twitch • alice • stream:101'):
            embed.set_footer(text=footer)
            i = self.click()
            await ui.StreamButtons().apply.callback(i)
            self.assertEqual(i.response.send_modal.await_count, int(footer == old))

    async def test_apply_opens_own_existing_review_flow_and_pending_is_not_resubmitted(self):
        await self.tick(live())
        self.restart()
        controls = ui.StreamButtons()
        self.assertTrue(controls.is_persistent())
        i = self.click()
        await controls.apply.callback(i)
        modal = i.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, ui.center.Application)
        self.assertEqual(modal.uid, 1)
        i.response.defer.assert_not_awaited()
        self.assertNotIn('applications', self.cog.store.state)
        self.cog.store.state['applications'] = {'1': dict(id='req', status='pending', login='my_channel')}
        i = self.click()
        await controls.apply.callback(i)
        i.response.send_modal.assert_not_awaited()
        sent = i.response.send_message.await_args
        self.assertTrue(sent.kwargs['ephemeral'])
        self.assertIn('等待管理員審核', sent.args[0])
        self.assertNotIn('my_channel', self.entries)
        self.channel.send.assert_awaited_once()
        self.assertFalse(self.db.mine(GUILD, 1))

    async def test_live_button_to_private_tft_card_no_signup_or_dm(self):
        from features import stream_plans
        from copy import deepcopy
        await self.tick(dict(live(), game_name='Teamfight Tactics'))
        cid, game = stream_plans.DESTINATIONS['teamfight tactics']
        plan = dict(guild=GUILD, channel=cid, message=6969, id='tft', game=game,
                    party=1, capacity=2, mode='雙人搭檔', start=3000, status='open', members=[])
        original = deepcopy(plan)
        book = N(clock=lambda: 1000, all=lambda: [deepcopy(plan)], get=lambda key: deepcopy(plan))
        cog = N(bot=self.bot, book=book)
        self.bot.get_cog = {'SquadPlans': cog, 'StreamAlerts': self.cog}.get
        self.bot.is_ready = lambda: True
        i = self.click()
        dest = N(id=cid, permissions_for=lambda member: N(send_messages=True))
        with (patch.object(stream_plans.plans, 'source', new_callable=AsyncMock),
                patch.object(stream_plans.plans, 'fresh_source', AsyncMock(return_value=(N(id=1, pending=False), dest))),
                patch.object(stream_plans, 'configured_game', return_value=game)):
            await ui.StreamButtons().plans.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        i.followup.send.assert_awaited_once()
        self.assertIn(f'/{cid}/6969', i.followup.send.await_args.args[0])
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.assertEqual(plan, original)
        self.messages[1000].edit.assert_not_awaited()
        self.channel.send.assert_awaited_once()
        self.people[1].send.assert_not_awaited()
        self.assertFalse(self.db.mine(GUILD, 1))

    async def test_plans_uses_latest_game_without_mutating_original_card_or_following(self):
        await self.tick(dict(live(), game_name='Original'))
        await self.tick(dict(live(), game_name='Latest'))
        self.restart()
        self.messages[1000].embeds[0].description = 'Forged'
        plans, i = AsyncMock(), self.click()
        with patch.dict('sys.modules', {'features.stream_plans': N(show_game_plans=plans)}):
            await ui.StreamButtons().plans.callback(i)
        i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        plans.assert_awaited_once_with(i, 'Latest')
        self.channel.send.assert_awaited_once()
        self.messages[1000].edit.assert_not_awaited()
        self.assertFalse(self.db.mine(GUILD, 1))
        self.people[1].send.assert_not_awaited()

    async def test_card_actions_check_message_binding_access_identity_and_freshness(self):
        await self.tick(dict(live(), game_name='Game'))
        entry = self.entries['alice']
        plans = AsyncMock()
        controls = ui.StreamButtons()

        async def rejected():
            apply, browse = self.click(), self.click()
            await controls.apply.callback(apply)
            await controls.plans.callback(browse)
            apply.response.send_modal.assert_not_awaited()
            self.assertTrue(apply.response.send_message.await_args.kwargs['ephemeral'])
            self.assertTrue(browse.followup.send.await_args.kwargs['ephemeral'])
            plans.assert_not_awaited()

        with patch.dict('sys.modules', {'features.stream_plans': N(show_game_plans=plans)}):
            for change in (dict(last_check=1), dict(message_id=199), dict(message_channel=999),
                           dict(stream_id='new'), dict(enabled=False), dict(twitch_id='999'),
                           dict(verified_stream=None), dict(pending={'id': 'new'})):
                with self.subTest(change=change), patch.dict(entry, change):
                    await rejected()
            self.channel.permissions_for.return_value.read_message_history = False
            await rejected()
            self.channel.permissions_for.return_value.read_message_history = True
            self.channel.fetch_message.side_effect = lambda mid: N(**{**vars(self.messages[mid]), 'author': N(id=1)})
            await rejected()
            self.channel.fetch_message.side_effect = self.messages.__getitem__
            with patch.object(self.db, 'card', return_value=None):
                await rejected()
            await self.tick(live())
            i = self.click()
            await controls.plans.callback(i)
            self.assertIn('未能識別', i.followup.send.await_args.args[0])
            plans.assert_not_awaited()
            await self.tick()
            await rejected()

    async def test_private_page_rechecks_live_card_and_offline_channel_on_each_open(self):
        self.cog.store.state['member_channel'] = self.channel.id
        await self.tick(live())
        self.follow()

        async def status():
            i = self.click()
            await CenterPanel().subscriptions.callback(i)
            i.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
            sent = i.followup.send.await_args
            self.assertTrue(sent.kwargs['ephemeral'])
            self.assertEqual(sent.kwargs['allowed_mentions'].to_dict()['parse'], [])
            return sent.args[0]

        self.assertIn('直播中', await status())
        self.channel.fetch_message.side_effect = discord.NotFound(N(status=404, reason='gone'), 'gone')
        self.assertIn('狀態未能核實', await status())
        self.channel.fetch_message.side_effect = self.messages.__getitem__
        with patch.dict(self.entries['alice'], last_check=1):
            self.assertIn('狀態未能核實', await status())
        self.guild.fetch_member.side_effect = lambda _: self.people[3]
        self.assertIn('狀態未能核實', await status())
        self.guild.fetch_member.side_effect = self.people.get
        await self.tick()
        self.assertIn('未開台', await status())
        self.channel.permissions_for.return_value.read_message_history = False
        self.assertIn('狀態未能核實', await status())
        self.assertEqual(self.db.mine(GUILD, 1), [('42', 'alice')])

    async def test_private_page_hides_status_if_access_changes_while_fetching(self):
        await self.tick(live())
        self.follow()
        for reason in ('history', 'rejoined', 'timeout'):
            with self.subTest(reason=reason):
                self.channel.permissions_for.return_value.read_message_history = True
                self.guild.fetch_member.side_effect = self.people.get

                async def revoke(mid):
                    if reason == 'history':
                        self.channel.permissions_for.return_value.read_message_history = False
                    elif reason == 'rejoined':
                        other = N(**{**vars(self.people[1]), 'joined_at': datetime.now(timezone.utc)})
                        self.guild.fetch_member.side_effect = lambda _: other
                    else:
                        self.guild.fetch_member.side_effect = TimeoutError()
                    return self.messages[mid]

                self.channel.fetch_message.side_effect = revoke
                i = self.click()
                await CenterPanel().subscriptions.callback(i)
                sent = i.followup.send.await_args
                self.assertTrue(sent.kwargs['ephemeral'])
                self.assertIn('狀態未能核實', sent.args[0])
                self.assertNotIn('直播中', sent.args[0])
                self.assertEqual(sent.kwargs['view'].children[0].options[0].value, '42')
                self.assertEqual(self.db.mine(GUILD, 1), [('42', 'alice')])

    async def test_card_actions_reject_revoked_access_during_fetch(self):
        await self.tick(dict(live(), game_name='Game'))

        async def revoke(mid):
            self.channel.permissions_for.return_value.read_message_history = False
            return self.messages[mid]

        self.channel.fetch_message.side_effect = revoke
        for button in (ui.StreamButtons().apply, ui.StreamButtons().plans):
            self.channel.permissions_for.return_value.read_message_history = True
            i = self.click()
            await button.callback(i)
            i.response.send_modal.assert_not_awaited()
            sent = i.followup.send if i.response.is_done() else i.response.send_message
            self.assertTrue(sent.await_args.kwargs['ephemeral'])
            self.assertIn('暫時無法完成核對', sent.await_args.args[0])

    async def test_failed_offline_edit_cannot_refresh_old_card_as_live(self):
        await self.tick(dict(live(), game_name='Game'))
        self.messages[1000].edit.side_effect = TimeoutError()
        await self.tick()
        self.restart()
        self.assertEqual(self.entries['alice']['stream_id'], '101')
        self.assertIsNone(ui.status_source(self.cog.store.state, 'alice', '42'))
        i = self.click()
        await ui.StreamButtons().plans.callback(i)
        self.assertTrue(i.followup.send.await_args.kwargs['ephemeral'])
        self.channel.send.assert_awaited_once()

    async def test_footer_changes_during_fresh_check_cannot_open_actions(self):
        await self.tick(dict(live(), game_name='Game'))

        async def stale(mid):
            self.messages[mid].embeds[0].set_footer(text=ui.card_footer('alice', '101', ended=True))
            return self.messages[mid]

        self.channel.fetch_message.side_effect = stale
        i = self.click()
        await ui.StreamButtons().apply.callback(i)
        i.response.send_modal.assert_not_awaited()
        self.assertTrue(i.response.send_message.await_args.kwargs['ephemeral'])
