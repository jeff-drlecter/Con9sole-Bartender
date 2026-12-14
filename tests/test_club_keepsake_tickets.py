"""Offline keepsake evidence from the existing observed attendance entry point."""
from datetime import datetime, UTC
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch

from features import club_keepsake_tickets as tickets
from features.community_outcomes import HK, Outcomes


class TicketEvidenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'outcomes.sqlite3'
        self.now = 100
        self.store = Outcomes(self.path, clock=lambda: self.now)

    def see(self, session, stamp, *members, guild=1, source=8, voice=9, origin='linked', test=False):
        self.now = stamp
        self.store.observe(guild, session, None, [NS(id=uid, bot=uid == 99) for uid in members],
                           test=test, source=dict(channel=source, voice=voice, origin=origin))

    def awards(self, *, visible=(8, 9), excluded=(), now=300000):
        since, rows = tickets.observe_ticket_matches(self.path, 1, 10, now, excluded=excluded)
        self.assertEqual(since, 100)
        return tickets.voice_awards(rows, visible)

    def test_distinct_samples_for_same_room_same_day_and_nearby_time_do_not_match(self):
        self.see('same-room', 150, 10)
        self.see('same-room', 150.001, 11)
        self.store.mark_coplay(1, 'same-room', 9, 270)  # No qualifying pair is stored.
        self.see('one-room', 280, 10)
        self.see('another-room', 280, 11)
        self.see('bot-only-peer', 290, 10, 99)
        self.assertEqual(self.awards(), set())

    def test_repeat_requires_same_peer_and_two_distinct_sessions(self):
        self.see('first', 150, 10, 11)
        self.see('other-peer', 160, 10, 12)
        self.see('first', 90000, 10, 11)  # Same ongoing session on a different day.
        self.assertEqual(self.awards(), {'first'})
        self.see('repeat', 90001, 10, 11, source=18, voice=19, origin='natural')
        self.assertEqual(self.awards(), {'first'})  # Repeat source still inaccessible.
        self.assertEqual(self.awards(visible=(8, 9, 18, 19)), {'first', 'repeat'})
        self.assertEqual(self.awards(visible=(8, 9, 18)), {'first'})  # Both sources required.
        self.assertEqual(self.awards(visible=(8, 9, 18, 19), excluded=(18,)), {'first'})
        self.assertEqual(self.awards(visible=(8, 9, 18, 19), excluded=(19,)), {'first'})

    def test_no_test_other_guild_origin_future_or_old_samples_and_read_only(self):
        self.see('test', 130, 10, 11, test=True)
        self.see('other-guild', 140, 10, 11, guild=2)
        self.see('unknown', 145, 10, 11, origin='unknown')
        self.see('old', 90, 10, 11)
        self.see('future', 150, 10, 11)
        before = self.path.read_bytes()
        self.assertEqual(self.awards(now=149), set())
        self.assertEqual(before, self.path.read_bytes())

    def test_limits_return_unknown_and_missing_database_is_not_created(self):
        self.see('one', 130, 10, 11, 12)
        for name in ('MAX_MATCHES', 'MAX_CHANNELS'):
            with patch.object(tickets, name, 1), self.assertRaises(ValueError):
                self.awards()
        missing = self.path.with_name('missing.sqlite3')
        with self.assertRaises(sqlite3.Error):
            tickets.observe_ticket_matches(missing, 1, 10, 150)
        self.assertFalse(missing.exists())

    def test_anniversary_uses_hong_kong_midnight_and_missing_join_date(self):
        joined = datetime(2025, 12, 9, 16, tzinfo=UTC)  # 10 Dec in Hong Kong.
        boundary = datetime(2026, 12, 10, tzinfo=HK).timestamp()
        self.assertFalse(tickets.anniversary_reached(joined, boundary - 1))
        self.assertTrue(tickets.anniversary_reached(joined, boundary))
        self.assertTrue(tickets.anniversary_reached(joined, boundary + 86400))
        self.assertFalse(tickets.anniversary_reached(None, boundary))
        self.assertFalse(tickets.anniversary_reached(joined.replace(tzinfo=None), boundary))
        leap = datetime(2024, 2, 29, tzinfo=HK)
        march = datetime(2025, 3, 1, tzinfo=HK).timestamp()
        self.assertFalse(tickets.anniversary_reached(leap, march - 1))
        self.assertTrue(tickets.anniversary_reached(leap, march))
