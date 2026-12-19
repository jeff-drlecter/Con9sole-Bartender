import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.twitch_alerts import AlertStore, normalize_login, transition
from cogs.stream_alerts import StreamAlerts, StreamAdmin, StreamPanel, TwitchAPI, authorized

STREAM = {'id': 'one', 'user_login': 'alice', 'user_name': 'Alice', 'user_id': '42',
          'started_at': '2026-11-11T18:00:00Z', 'title': 'Test', 'game_name': 'Game'}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.sqlite3'
        self.store = AlertStore(self.path, json.dumps([{'login': 'Alice', 'group': 'member'},
                                                     {'login': 'Bob', 'group': 'partner'}]))

    def test_roster_and_disabled_delivery_survive_restart(self):
        self.assertFalse(self.store.state['enabled'])
        self.store.state['partner_minutes'] = 60
        self.store.save()
        restarted = AlertStore(self.path, 'invalid bootstrap ignored for existing store')
        self.assertEqual(set(restarted.state['entries']), {'alice', 'bob'})
        self.assertEqual(restarted.state['partner_minutes'], 60)

    def test_separate_cadence_never_treats_skipped_partners_as_offline(self):
        for e in self.store.state['entries'].values():
            e['last_check'] = 100
        self.assertEqual(self.store.due(400), ['alice'])
        self.assertEqual(self.store.due(1900), ['alice', 'bob'])
        self.store.state['entries']['bob']['enabled'] = False
        self.assertEqual(self.store.due(99999), ['alice'])

    def test_baseline_then_live_then_same_session_then_offline(self):
        e = self.store.state['entries']['alice']
        self.assertEqual(transition(e, STREAM), 'baseline')
        e.update(initialized=True, stream_id='one')
        self.assertEqual(transition(e, STREAM), 'unchanged')
        self.assertEqual(transition(e, None), 'offline')
        self.assertEqual(transition(e, {**STREAM, 'id': 'two'}), 'live')
        e['pending'] = {'stream': STREAM}
        self.assertEqual(transition(e, None), 'pending')

    def test_duplicate_and_url_validation(self):
        self.assertEqual(normalize_login('https://www.twitch.tv/Alice/'), 'alice')
        for value in ('alice?x=1', '<@123>', 'https://evil.example/alice'):
            with self.assertRaises(ValueError):
                normalize_login(value)
        with self.assertRaises(ValueError):
            self.store.add('ALICE', 'partner')

    def test_corrupt_state_fails_closed(self):
        self.path.write_bytes(b'not sqlite')
        with self.assertRaises(Exception):
            AlertStore(self.path)


class AsyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cog = StreamAlerts(SimpleNamespace())
        self.cog.store = AlertStore(Path(self.tmp.name) / 'state.sqlite3', '[{"login":"alice","group":"member"}]')
        self.cog.api = SimpleNamespace(requests=1, streams=AsyncMock(return_value={}))
        self.cog.channel = lambda group: None
        self.cog.store.state['enabled'] = True

    async def tick(self):
        await self.cog.poll.coro(self.cog)

    async def test_initial_live_is_silent_and_repeated_poll_does_not_post(self):
        self.cog.api.streams.return_value = {'alice': STREAM}
        self.cog.send_live = AsyncMock()
        self.cog.end_card = AsyncMock()
        await self.tick()
        e = self.cog.store.state['entries']['alice']
        e['last_check'] = 0
        await self.tick()
        self.cog.send_live.assert_not_awaited()
        self.assertEqual(e['stream_id'], 'one')

    async def test_api_failure_never_changes_live_state(self):
        e = self.cog.store.state['entries']['alice']
        e.update(initialized=True, stream_id='one')
        self.cog.api.streams.side_effect = RuntimeError('API down')
        self.cog.end_card = AsyncMock()
        with patch('cogs.stream_alerts.asyncio.sleep', new=AsyncMock()):
            await self.tick()
        self.cog.end_card.assert_not_awaited()
        self.assertEqual(e['stream_id'], 'one')
        self.assertEqual(e['last_check'], 0)

    async def test_failed_send_preserves_pending_for_restart_and_waits_cadence(self):
        e = self.cog.store.state['entries']['alice']
        e['initialized'] = True
        self.cog.api.streams.return_value = {'alice': STREAM}
        async def fail(*args):
            e['pending'] = {'stream': STREAM, 'channel': 123, 'reserved_at': 1}
            raise RuntimeError('network')
        self.cog.send_live = fail
        await self.tick()
        restarted = AlertStore(self.cog.store.path)
        self.assertEqual(restarted.state['entries']['alice']['pending']['stream']['id'], 'one')
        self.assertFalse(self.cog.store.due(__import__('time').time()))

    async def test_stream_request_is_explicitly_bounded_and_malformed_fails(self):
        api = TwitchAPI(None, 'client', 'secret')
        api.get = AsyncMock(return_value={'data': [STREAM]})
        self.assertEqual(await api.streams(['alice']), {'alice': STREAM})
        self.assertIn(('first', '100'), api.get.await_args.args[1])
        api.get.return_value = {'data': [{}]}
        with self.assertRaises(RuntimeError):
            await api.streams(['alice'])
        api.get.side_effect = [{'data': [STREAM], 'pagination': {'cursor': 'next'}}, {'data': []}]
        self.assertEqual(await api.streams(['alice']), {'alice': STREAM})
        self.assertIn(('after', 'next'), api.get.await_args.args[1])

    async def test_incomplete_or_looping_pagination_never_returns_partial_live_map(self):
        api = TwitchAPI(None, 'client', 'secret')
        api.get = AsyncMock(side_effect=[{'data': [STREAM], 'pagination': {'cursor': 'next'}},
                                        RuntimeError('page two failed')])
        with self.assertRaises(RuntimeError):
            await api.streams(['alice'])
        api.get = AsyncMock(return_value={'data': [STREAM], 'pagination': {'cursor': 'same'}})
        with self.assertRaises(RuntimeError):
            await api.streams(['alice'])

    async def test_conflicting_paged_display_names_do_not_change_the_group(self):
        api = TwitchAPI(None, 'client', 'secret')
        api.get = AsyncMock(side_effect=[{'data': [STREAM], 'pagination': {'cursor': 'next'}},
                                         {'data': [dict(STREAM, user_name='家用夠の 小晴')]}])
        result = await api.streams(['alice'])
        self.assertIsNone(result['alice'].get('user_name'))
        self.assertEqual(result['alice']['id'], STREAM['id'])
        self.assertEqual(api.get.await_count, 2)

    async def test_token_cached_and_401_refresh_only_once(self):
        api = TwitchAPI(None, 'client', 'secret')
        api.request = AsyncMock(side_effect=[{'access_token': 'TOKEN', 'expires_in': 4000},
                                             {'client_id': 'client', 'expires_in': 4000}])
        self.assertEqual(await api.access_token(), 'TOKEN')
        self.assertEqual(await api.access_token(), 'TOKEN')
        self.assertEqual(api.request.await_count, 2)
        api.request = AsyncMock(side_effect=[RuntimeError('Twitch HTTP 401'),
            {'access_token': 'NEW', 'expires_in': 4000}, {'client_id': 'client'}, {'data': []}])
        self.assertEqual(await api.get('users', []), {'data': []})
        self.assertEqual(api.token, 'NEW')

    async def test_ui_rows_and_no_helper_authority(self):
        view = StreamAdmin(self.cog)
        self.assertLessEqual(len(view.children), 25)
        self.assertTrue(all(sum(x.row == row for x in view.children if not isinstance(x, __import__('discord').ui.Select)) <= 5 for row in range(5)))
        self.assertTrue(StreamPanel().is_persistent())
        inter = SimpleNamespace(guild_id=123, user=SimpleNamespace(), response=SimpleNamespace(
            is_done=lambda:False, send_message=AsyncMock()))
        self.assertFalse(await authorized(inter))

    async def test_panel_reports_unloaded_extension_privately(self):
        inter = SimpleNamespace(client=SimpleNamespace(get_cog=lambda name: None),
                                response=SimpleNamespace(send_message=AsyncMock()))
        await StreamPanel().open.callback(inter)
        inter.response.send_message.assert_awaited_once()
        self.assertTrue(inter.response.send_message.await_args.kwargs['ephemeral'])

    async def test_three_card_states_keep_title_and_exactly_one_destination(self):
        stream = dict(STREAM, title='同場夜波', game_name='EA SPORTS FC')
        vod = 'https://www.twitch.tv/videos/555'
        for ended, archive, label in ((False, None, '觀看直播'), (True, vod, '重溫 VOD'), (True, None, '前往頻道')):
            embed, view = self.cog.card('alice', stream, ended=ended, vod=archive)
            self.assertIn('Alice', embed.author.name)
            self.assertIn('已收台' if ended else '直播中', embed.author.name)
            self.assertEqual(embed.title, '同場夜波')
            self.assertFalse(embed.url)
            self.assertIn('EA SPORTS FC', embed.description)
            self.assertIn('<t:', embed.description)
            self.assertNotIn('https://', embed.description)
            self.assertEqual(bool(embed.image.url), not ended)
            self.assertEqual('暫未確認同場重溫' in embed.description, ended and not archive)
            links = [(b.label, b.url) for b in view.children if b.url]
            self.assertEqual(links, [(label, archive or 'https://www.twitch.tv/alice')])
            self.assertEqual([b.label for b in view.children].count('自薦開台'), 1)
        for title, game, expected in [('', '遊戲', '遊戲'), (None, '  ', 'Alice'), ('夜' * 300, '', '夜' * 256)]:
            embed, _ = self.cog.card('alice', dict(stream, title=title, game_name=game), ended=True)
            self.assertEqual(embed.title, expected)

    async def test_only_same_broadcast_can_supply_archive_on_original_message(self):
        import discord
        channel = unittest.mock.MagicMock(spec=discord.TextChannel)
        channel.guild = SimpleNamespace(id=__import__('config').GUILD_ID)
        self.cog.bot = SimpleNamespace(get_channel=lambda _: channel)
        channel.send = AsyncMock()
        stream = dict(STREAM, id='101')
        video = dict(id='555', user_id='42', stream_id='101', type='archive',
                     created_at='2026-11-11T18:00:05Z', url='https://www.twitch.tv/videos/555')
        for change, valid in [({'stream_id': '100'}, False), ({}, True), ({'stream_id': None}, False),
                              ({'user_id': '43'}, False), ({'type': 'highlight'}, False),
                              ({'created_at': '2026-11-11T18:30:01Z'}, False),
                              ({'url': video['url'] + '/unrelated'}, False), ({'id': '556'}, False),
                              ({'created_at': None}, False), ('empty', False), ('timeout', False)]:
            with self.subTest(change=change):
                message = SimpleNamespace(edit=AsyncMock())
                channel.fetch_message = AsyncMock(return_value=message)
                self.cog.api.get = (AsyncMock(side_effect=asyncio.TimeoutError) if change == 'timeout'
                                    else AsyncMock(return_value={'data': [] if change == 'empty'
                                                                else [dict(video, **change)]}))
                entry = self.cog.store.state['entries']['alice']
                entry.update(stream=stream, started_at=stream['started_at'], stream_id='101',
                             message_id=456, message_channel=123)
                await self.cog.end_card('alice', entry)
                self.cog.api.get.assert_awaited_once()
                channel.fetch_message.assert_awaited_once_with(456)
                message.edit.assert_awaited_once()
                channel.send.assert_not_awaited()
                kwargs = message.edit.await_args.kwargs
                self.assertEqual(kwargs['allowed_mentions'].to_dict(), {'parse': []})
                self.assertEqual([b.url for b in kwargs['view'].children if b.url],
                                 [video['url'] if valid else 'https://www.twitch.tv/alice'])
                self.assertEqual(kwargs['embed'].title, stream['title'])

    async def test_offline_card_has_no_live_image_or_inferred_end_time(self):
        embed, view = self.cog.card('alice', STREAM, ended=True)
        self.assertFalse(embed.image.url)
        self.assertIsNone(embed.timestamp)
        self.assertIn('暫未確認同場重溫', embed.description)
        self.assertEqual([item.label for item in view.children], ['自薦開台', '前往頻道'])

    async def test_restart_recovers_existing_card_without_second_send(self):
        import discord
        channel = unittest.mock.MagicMock(spec=discord.TextChannel)
        channel.id = 123
        channel.guild = SimpleNamespace(id=__import__('config').GUILD_ID)
        channel.send = AsyncMock()
        message = SimpleNamespace(id=456)
        self.cog.bot = SimpleNamespace(get_channel=lambda _: channel)
        self.cog.recover_pending = AsyncMock(return_value=message)
        e = self.cog.store.state['entries']['alice']
        e['pending'] = {'stream': STREAM, 'channel': 123, 'reserved_at': 1}
        await self.cog.send_live('alice', e, STREAM)
        channel.send.assert_not_awaited()
        self.assertEqual(e['message_id'], 456)
        self.assertIsNone(e['pending'])

    async def test_ended_pending_session_is_not_posted_late(self):
        import discord
        channel = unittest.mock.MagicMock(spec=discord.TextChannel)
        channel.guild = SimpleNamespace(id=__import__('config').GUILD_ID)
        channel.send = AsyncMock()
        self.cog.bot = SimpleNamespace(get_channel=lambda _: channel)
        self.cog.recover_pending = AsyncMock(return_value=None)
        e = self.cog.store.state['entries']['alice']
        e['pending'] = {'stream': STREAM, 'channel': 123, 'reserved_at': 1}
        await self.cog.send_live('alice', e, None)
        channel.send.assert_not_awaited()
        self.assertIsNone(e['pending'])

    async def test_offline_edits_original_instead_of_sending(self):
        import discord
        channel = unittest.mock.MagicMock(spec=discord.TextChannel)
        channel.guild = SimpleNamespace(id=__import__('config').GUILD_ID)
        message = SimpleNamespace(edit=AsyncMock())
        channel.fetch_message = AsyncMock(return_value=message)
        channel.send = AsyncMock()
        self.cog.bot = SimpleNamespace(get_channel=lambda _: channel)
        self.cog.api.get = AsyncMock(return_value={'data': []})
        e = self.cog.store.state['entries']['alice']
        e.update(stream=STREAM, started_at=STREAM['started_at'], stream_id='one', message_id=456, message_channel=123)
        await self.cog.end_card('alice', e)
        message.edit.assert_awaited_once()
        channel.send.assert_not_awaited()
        self.assertIsNone(e['stream_id'])


if __name__ == '__main__':
    unittest.main()
