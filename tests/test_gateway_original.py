"""Failure boundaries for ephemeral original-response reconciliation. Offline only."""
import asyncio
from copy import deepcopy
import sqlite3
import unittest
from unittest.mock import AsyncMock

from gateway_original import Original, PENDING, classify
from gateway_original_trial import Peer, StaticControl
from gateway_sender import claim, stage


class OriginalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE forms(form TEXT PRIMARY KEY, actor TEXT);
            CREATE TABLE attempts(iid TEXT PRIMARY KEY);
            CREATE TABLE jobs(iid TEXT PRIMARY KEY, digest TEXT, state TEXT);
            CREATE TABLE originals(iid TEXT PRIMARY KEY, digest TEXT, phase INT);
            INSERT INTO forms VALUES ('search', '100');
        """)
        data = dict(content='公會', components=[{'type': 1}], flags=64, allowed_mentions={'parse': []})
        self.job = ('123', 'search', dict(type=4, data=data))
        self.assertTrue(stage(self.db, *self.job))
        self.peer = Peer('123')
        self.now = 0
        self.reply = Original(self.db, self.job, self.peer, 0, lambda: self.now)

    async def start(self):
        self.assertTrue(await self.reply.prepare())
        self.assertTrue(claim(self.db, '123', self.reply.digest))

    async def test_missing_initial_ack_never_restarts_callback(self):
        self.peer.fault = 'lost-ack'
        self.assertFalse(await self.reply.prepare())
        self.assertFalse(await self.reply.prepare())
        self.assertFalse(claim(self.db, '123', self.reply.digest))
        self.assertFalse(await self.reply.recover())
        self.assertEqual((self.peer.posts, self.peer.patches), (1, 0))

    async def test_invalid_initial_id_cannot_authorize_edit(self):
        self.peer.fault = 'wrong-ack'
        self.assertFalse(await self.reply.prepare())
        self.assertFalse(await self.reply.recover())
        self.assertEqual((self.peer.posts, self.peer.patches), (1, 0))

    async def test_deadlines_checked_before_and_after_read(self):
        await self.start()
        self.now = 899
        async def stale_read(*args, **kwargs):
            self.now = 900
            return self.peer.cards[0]
        self.peer.get_original_interaction_response = AsyncMock(side_effect=stale_read)
        self.assertFalse(await self.reply.recover())
        self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.get_original_interaction_response.await_count, 1)
        self.assertEqual(self.peer.patches, 0)

    async def test_no_late_callback(self):
        self.now = 3
        self.assertFalse(await self.reply.prepare())
        self.assertFalse(claim(self.db, '123', self.reply.digest))
        self.assertEqual(self.peer.posts, 0)

    async def test_missing_or_untrusted_original_never_edits(self):
        await self.start()
        card = self.peer.cards[0]
        meta = card['interaction_metadata']
        for value in (None, {}, {'code': 10008}, {'code': 40060}, {'code': 10062},
                      {'retry_after': 3, 'global': True}, {'status': 503}, TimeoutError(),
                      dict(card, id='888'), dict(card, application_id='101'),
                      dict(card, flags=0), dict(card, flags=192), dict(card, content='newer page'),
                      dict(card, components=[{}]), dict(card, edited_timestamp='changed'),
                      dict(card, embeds=[{}]), dict(card, attachments=[{}]),
                      dict(card, interaction_metadata=None),
                      *(dict(card, interaction_metadata=dict(meta, **change)) for change in (
                          dict(id='124'), dict(type=3), dict(user={'id': '101'}),
                          dict(original_response_message_id='10')))):
            with self.subTest(value=type(value)):
                self.peer.get_original_interaction_response = AsyncMock(side_effect=[value])
                self.assertFalse(await self.reply.recover())
        self.assertEqual((self.peer.posts, self.peer.patches), (1, 0))

    async def test_result_needs_complete_match(self):
        await self.start()
        await self.reply.edit()
        original = deepcopy(self.peer.cards[0])
        for mismatch in (dict(content='other'), dict(components=[]), dict(flags=0)):
            self.peer.cards[0] = dict(original, **mismatch)
            self.assertFalse(await self.reply.recover())
        self.peer.cards[0] = original
        self.assertTrue(await self.reply.recover())
        self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.patches, 1)

    async def test_timeout_after_edit_confirmed_only_by_readback(self):
        await self.start()
        self.peer.fault = 'lost-ack'
        self.assertTrue(await self.reply.recover())
        self.assertEqual((self.peer.reads, self.peer.patches), (3, 1))

    async def test_changed_card_after_claim_stops_repair(self):
        await self.start()
        pending = self.peer.cards[0]
        self.peer.get_original_interaction_response = AsyncMock(
            side_effect=[pending, dict(pending, content='other menu')])
        self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.patches, 0)

    async def test_late_result_before_final_read_avoids_second_edit(self):
        await self.start()
        pending = self.peer.cards[0]
        self.peer.get_original_interaction_response = AsyncMock(
            side_effect=[pending, dict(pending, **self.reply.result)])
        self.assertTrue(await self.reply.recover())
        self.assertEqual(self.peer.patches, 0)

    async def test_second_loss_consumes_only_repair_budget(self):
        await self.start()
        self.peer.fault = 'dropped'
        for _ in range(3):
            self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.patches, 1)
        self.assertEqual(self.peer.cards[0]['content'], PENDING)

    async def test_two_readers_of_same_pending_message(self):
        await self.start()
        gate = asyncio.Barrier(2)
        observed = deepcopy(self.peer.cards[0])
        original = self.peer.get_original_interaction_response
        async def race(*args, **kwargs):
            if not self.db.execute('SELECT phase FROM originals').fetchone()[0]:
                await gate.wait()
                return observed
            return await original(*args, **kwargs)
        self.peer.get_original_interaction_response = race
        self.assertEqual(sorted(await asyncio.wait_for(asyncio.gather(
            self.reply.recover(), self.reply.recover()), 2)), [False, True])
        self.assertEqual((self.peer.posts, self.peer.patches), (1, 1))

    async def test_interactive_late_write_cannot_follow_a_repaired_result(self):
        await self.start()
        self.peer.fault = 'late'
        await self.reply.edit()
        self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.cards[0]['components'], [])
        self.peer.apply(*self.peer.delay)
        self.assertTrue(await self.reply.recover())
        self.peer.apply('PATCH', dict(content='next menu', components=[]))
        await self.reply.edit()
        self.assertFalse(await self.reply.recover())
        self.assertEqual(self.peer.cards[0]['content'], 'next menu')
        self.assertEqual(self.peer.patches, 1)

    async def test_static_control_is_unsafe_for_navigation(self):
        self.reply = StaticControl(self.db, self.job, self.peer, 0, lambda: self.now)
        await self.start()
        self.peer.fault = 'late'
        await self.reply.edit()
        self.assertTrue(await self.reply.recover())
        self.peer.apply('PATCH', dict(content='next menu', components=[]))
        self.peer.apply(*self.peer.delay)
        self.assertNotEqual(self.peer.cards[0]['content'], 'next menu')
        self.assertEqual(self.peer.patches, 2)

    async def test_interactive_lost_edit_never_retried_from_stale_placeholder(self):
        await self.start()
        self.peer.fault = 'dropped'
        await self.reply.edit()
        await self.reply.edit()
        self.assertFalse(await self.reply.recover())
        self.assertTrue(self.reply.current('uncertain', 900))
        self.assertEqual(self.peer.patches, 1)

    async def test_repair_fences_original_writer_before_edit(self):
        await self.start()
        self.peer.fault = 'dropped'
        await self.reply.recover()
        await self.reply.edit()
        self.assertEqual(self.peer.patches, 1)

    async def test_no_edit_without_binding_or_same_payload(self):
        await self.start()
        self.assertEqual(classify(self.peer.cards[0], '123', None, self.reply.result), 'unknown')
        self.job[2]['data']['content'] += ' changed'
        self.assertFalse(await self.reply.recover())
        self.assertEqual((self.peer.reads, self.peer.patches), (0, 0))
