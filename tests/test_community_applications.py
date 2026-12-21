from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from core.sqlite_storage import connect_sqlite
from features import community_applications as apps

TEAM = (10, 'fc-001', 1)
PIC = (20, '2026-01-01T00:00:00+00:00', 'ea', 'HK')
MEMBER = (30, '2026-02-01T00:00:00+00:00')
HANDLE = 'Player_01'


class ApplicationStoreTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.path = Path(folder) / 'stats.sqlite3'
        self.enterContext(patch.object(apps, 'STATS_DB', self.path))
        self.request = uuid4().hex

    def pending(self):
        grant = apps.configure(*TEAM, *PIC, None)
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, self.request)
        return grant

    def assert_closed(self, status):
        self.assertEqual(apps.mine(10, *MEMBER)[0].status, status)
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT handle FROM community_applications').fetchall(), [(None,)])

    def test_unused_directory_edits_create_nothing(self):
        apps.invalidate(*TEAM[:2])
        self.assertFalse(self.path.exists())
        with connect_sqlite(self.path) as db:
            db.execute('CREATE TABLE unrelated (id INTEGER)')
            db.execute('INSERT INTO unrelated VALUES (7)')
        apps.invalidate(*TEAM[:2])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [('unrelated',)])
        self.pending()
        apps.invalidate(*TEAM[:2])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT * FROM unrelated').fetchall(), [(7,)])

    def test_validation_and_no_private_error_values(self):
        for provider, value in [('ea', HANDLE), ('riot', 'Player Name#HK'), ('steam', '00123'),
                                ('wwm', '00278'), ('xbox', 'Game Tag#07')]:
            self.assertEqual(apps.validate_handle(provider, value), value)
        for value in (None, '', ' ', 'https://t.example', 'discord.gg/invite', 'www.example.net',
                      'example。com', 'http：／／x', '127.0.0.1', '@everyone', 'x\n', 'z\u202e', '<@1>'):
            with self.assertRaises(ValueError) as caught:
                apps.validate_handle('ea', value)
            if value and value.strip():
                self.assertNotIn(value, str(caught.exception))
        for pic in [(20, '', 'ea', 'HK'), (20, 'then', 'other', 'HK'), (True, 'then', 'ea', 'HK'),
                    (20, 'then', 'ea', 'a'*33), (20, 'then', 'ea', '@here')]:
            self.assertRaises(ValueError, apps.configure, *TEAM, *pic, None)
        grant = self.pending()
        for member, joined, handle, request in [(*PIC[:2], HANDLE, uuid4().hex), (31, '', HANDLE, uuid4().hex),
                                                 (31, 'now', 'a#b', uuid4().hex), (31, 'now', HANDLE, 'id')]:
            self.assertRaises(ValueError, apps.submit, *TEAM, grant, member, joined, handle, request)
        self.assertEqual(len(apps.queue(*TEAM, grant)), 1)

    def test_private_lists_and_per_grant_scope(self):
        grant = self.pending()
        detail = apps.detail(*TEAM, grant, self.request)
        self.assertEqual(detail.handle, HANDLE)
        self.assertNotIn(HANDLE, repr(detail))
        self.assertEqual(apps.queue(*TEAM, grant), apps.mine(10, *MEMBER))
        self.assertFalse(hasattr(apps.queue(*TEAM, grant)[0], 'handle'))
        for owner in [(11, *MEMBER), (10, 31, MEMBER[1]), (10, 30, 'rejoined')]:
            self.assertEqual(apps.mine(*owner), [])
            self.assertRaises(ValueError, apps.withdraw, *owner, self.request)
        for other in [(11, 'fc-001', 1), (10, 'fc-002', 1)]:
            new = apps.configure(*other, *PIC, None)
            self.assertEqual(apps.queue(*other, new), [])
            self.assertRaises(ValueError, apps.detail, *other, new, self.request)
            self.assertRaises(ValueError, apps.decide, *other, new, self.request, True)
            self.assertRaises(ValueError, apps.submit, *other, grant, *MEMBER, HANDLE, uuid4().hex)
        for invalid in [None, replace(grant, pic=21), replace(grant, pic_joined='rejoined')]:
            self.assertRaises(ValueError, apps.detail, *TEAM, invalid, self.request)
        self.assertRaises(ValueError, apps.decide, *TEAM, grant, self.request, 1)
        apps.withdraw(10, *MEMBER, self.request)
        self.assert_closed('withdrawn')
        self.assertRaises(ValueError, apps.decide, *TEAM, grant, self.request, True)

    def test_first_approval_is_private_final_and_only_closes_one_request(self):
        grant = self.pending()
        other = uuid4().hex
        apps.submit(*TEAM, grant, 31, MEMBER[1], 'Player_02', other)
        apps.decide(*TEAM, grant, self.request, True)
        self.assertRaises(ValueError, apps.decide, *TEAM, grant, self.request, False)
        self.assertRaises(ValueError, apps.withdraw, 10, *MEMBER, self.request)
        self.assertRaises(ValueError, apps.submit, *TEAM, grant, *MEMBER, HANDLE, self.request)
        self.assertEqual([r.status for r in apps.mine(10, *MEMBER)], ['approved'])
        self.assertEqual([r.request_id for r in apps.queue(*TEAM, grant)], [other])
        self.assertEqual(apps.mine(10, *PIC[:2]), [])
        self.assertEqual(apps.mine(10, MEMBER[0], 'rejoined'), [])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT handle FROM community_applications ORDER BY rowid').fetchall(),
                             [(None,), ('Player_02',)])

    def test_grant_cas_revoke_and_same_pic_regrant_never_transfer_consent(self):
        grant = self.pending()
        self.assertEqual(grant, apps.configure(*TEAM, *PIC, grant))
        self.assertRaises(ValueError, apps.configure, *TEAM, *PIC, None)
        changed = apps.configure(*TEAM, *PIC[:3], 'TW', grant)
        self.assert_closed('revoked')
        self.assertNotEqual(grant.token, changed.token)
        self.assertRaises(ValueError, apps.configure, *TEAM, *PIC, grant)
        self.assertRaises(ValueError, apps.queue, *TEAM, grant)
        self.assertEqual(apps.queue(*TEAM, changed), [])
        self.assertRaises(ValueError, apps.detail, *TEAM, changed, self.request)
        apps.configure(*TEAM, None, None, None, None, changed)
        self.assertIsNone(apps.config(*TEAM))
        self.assertNotEqual(grant.token, apps.configure(*TEAM, *PIC, None).token)
        self.assertRaises(ValueError, apps.submit, *TEAM, grant, *MEMBER, HANDLE, uuid4().hex)

    def test_directory_invalidation_and_revision_fence(self):
        old = self.pending()
        apps.invalidate(*TEAM[:2])
        self.assert_closed('revoked')
        self.assertIsNone(apps.config(*TEAM))
        new = apps.configure(*TEAM, *PIC, None)
        self.assertNotEqual(old.token, new.token)
        apps.submit(*TEAM, new, *MEMBER, HANDLE, uuid4().hex, previous=self.request)
        self.assertIsNone(apps.config(10, 'fc-001', 2))
        self.assertRaises(ValueError, apps.configure, *TEAM, *PIC, None)
        self.assertRaises(ValueError, apps.queue, *TEAM, new)
        self.assertEqual([r.status for r in apps.mine(10, *MEMBER)], ['revoked', 'revoked'])

    def test_expiry_scrubs_on_failed_review_then_drops_result_retaining_only_replay_id(self):
        with patch.object(apps, 'time') as clock:
            clock.time.return_value = 100
            grant = self.pending()
            clock.time.return_value += apps.TTL
            self.assertRaises(ValueError, apps.detail, *TEAM, grant, self.request)
            with connect_sqlite(self.path) as db:
                self.assertEqual(db.execute('SELECT status,handle FROM community_applications').fetchone(),
                                 ('expired', None))
            self.assertEqual(apps.queue(*TEAM, grant), [])
            clock.time.return_value += apps.TTL
            self.assertEqual(apps.mine(10, *MEMBER), [])
            self.assertRaises(ValueError, apps.submit, *TEAM, grant, *MEMBER, HANDLE, self.request)

    def test_restart_and_replay_do_not_restore_rejected_request(self):
        grant = apps.configure(*TEAM, *PIC, None)
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, self.request, result_dm=True)
        self.assertTrue(apps.decide(*TEAM, grant, self.request, False, applicant=MEMBER))
        self.assert_closed('rejected')
        subprocess.run([sys.executable, '-c', f"""
from features import community_applications as apps
grant = apps.config(*{TEAM!r})
try:
    apps.decide(*{TEAM!r}, grant, {self.request!r}, False, applicant={MEMBER!r})
except ValueError:
    pass
else:
    raise AssertionError('decision replayed')
try:
    apps.submit(*{TEAM!r}, grant, *{MEMBER!r}, {HANDLE!r}, {self.request!r}, previous={self.request!r})
except ValueError:
    pass
else:
    raise AssertionError('replayed')
"""], cwd=Path(__file__).resolve().parents[1], check=True, timeout=15,
                       env={'DRINK_DATA_DIR': str(self.path.parent), 'STATS_DB_PATH': str(self.path)})
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, uuid4().hex, previous=self.request)
        self.assertEqual([r.status for r in apps.mine(10, *MEMBER)], ['pending', 'rejected'])

    def test_preview_before_intervening_submission_and_withdrawal_is_stale(self):
        grant = apps.configure(*TEAM, *PIC, None)
        snapshot = apps.preview_version(*TEAM, grant, *MEMBER)
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, self.request)
        self.assertRaises(ValueError, apps.preview_version, *TEAM, grant, *MEMBER)
        apps.withdraw(10, *MEMBER, self.request)
        self.assertRaises(ValueError, apps.submit, *TEAM, grant, *MEMBER, HANDLE, uuid4().hex,
                          previous=snapshot)
        self.assert_closed('withdrawn')

    def test_newer_membership_revokes_only_own_old_request_and_preserves_receipts(self):
        grant = self.pending()
        other = (10, 'fc-002', 1)
        second = apps.configure(*other, *PIC, None)
        apps.submit(*other, second, *MEMBER, HANDLE, uuid4().hex)
        apps.submit(*TEAM, grant, 31, MEMBER[1], 'Other_ID', uuid4().hex)
        new = (MEMBER[0], '2026-02-01T00:00:00.001000+00:00')
        for bad in ('invalid', '2026-02-02', '2026-01-31T23:00:00-01:00'):
            self.assertRaises(ValueError, apps.preview_version, *TEAM, grant, MEMBER[0], bad)
        self.assertEqual(apps.detail(*TEAM, grant, self.request).handle, HANDLE)
        previous = apps.preview_version(*TEAM, grant, *new)
        self.assertEqual(previous, self.request)
        self.assertEqual(apps.mine(10, *new), [])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT status,handle FROM community_applications WHERE request_id=?',
                                        (previous,)).fetchone(), ('revoked', None))
        self.assertEqual([r.member for r in apps.queue(*TEAM, grant)], [31])
        self.assertEqual([r.member for r in apps.queue(*other, second)], [MEMBER[0]])
        self.assertRaises(ValueError, apps.submit, *TEAM, grant, *new, HANDLE, previous, previous=previous)
        token = uuid4().hex
        apps.submit(*TEAM, grant, *new, HANDLE, token, previous=previous)
        self.assertRaises(ValueError, apps.preview_version, *TEAM, grant, *MEMBER)
        self.assertEqual(apps.detail(*TEAM, grant, token).joined, new[1])

    def race(self, jobs):
        barrier = Barrier(len(jobs))

        def run(job):
            barrier.wait(timeout=5)
            try:
                job()
                return 1
            except ValueError:
                return 0

        with ThreadPoolExecutor(len(jobs)) as pool:
            self.assertEqual(sum(pool.map(run, jobs)), 1)

    def test_simultaneous_config_updates_cannot_take_over_an_existing_request(self):
        grant = self.pending()
        self.race([lambda pic=pic: apps.configure(*TEAM, pic, *PIC[1:], grant) for pic in (21, 22)])
        self.assert_closed('revoked')
        winner = apps.config(*TEAM)
        self.assertIn(winner.pic, (21, 22))
        self.assertEqual(apps.queue(*TEAM, winner), [])
        self.assertRaises(ValueError, apps.detail, *TEAM, winner, self.request)
        self.assertRaises(ValueError, apps.decide, *TEAM, grant, self.request, True)

    def test_simultaneous_clicks_one_pending_one_decision(self):
        grant = apps.configure(*TEAM, *PIC, None)
        self.race([lambda rid=rid: apps.submit(*TEAM, grant, *MEMBER, HANDLE, rid)
                   for rid in [self.request, self.request, uuid4().hex]])
        request = apps.queue(*TEAM, grant)[0].request_id
        self.race([lambda: apps.decide(*TEAM, grant, request, True),
                   lambda: apps.decide(*TEAM, grant, request, False),
                   lambda: apps.withdraw(10, *MEMBER, request)])
        self.assertEqual(apps.queue(*TEAM, grant), [])
        self.assertRaises(ValueError, apps.submit, *TEAM, grant, *MEMBER, HANDLE, request)
        self.assertIn(apps.mine(10, *MEMBER)[0].status, {'approved', 'rejected', 'withdrawn'})
        self.assertRaises(ValueError, apps.detail, *TEAM, grant, request)

    def test_only_one_matching_decision_can_consume_dm_consent(self):
        grant = apps.configure(*TEAM, *PIC, None)
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, self.request, result_dm=True)
        for other in [(31, MEMBER[1]), (30, 'rejoined')]:
            self.assertRaises(ValueError, apps.decide, *TEAM, grant, self.request, True, applicant=other)
        attempts = []

        def decide(value):
            attempts.append(apps.decide(*TEAM, grant, self.request, value, applicant=MEMBER))

        self.race([lambda: decide(True), lambda: decide(False), lambda: decide(True)])
        self.assertEqual(attempts, [True])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT * FROM community_result_dm_consent').fetchall(), [])

    def test_legacy_table_layout_and_withdrawn_consent_cleanup(self):
        grant = apps.configure(*TEAM, *PIC, None)
        with connect_sqlite(self.path) as db:
            db.execute('DROP TABLE community_result_dm_consent')
            db.execute('INSERT INTO community_application_receipts VALUES (?)', (self.request,))
            db.execute("INSERT INTO community_applications VALUES (?,?,?,?,?,'pending',?,?)",
                       (self.request, *TEAM[:2], *MEMBER, HANDLE, 9999999999))
            apps.create_schema(db)
        self.assertFalse(apps.decide(*TEAM, grant, self.request, True, applicant=MEMBER))
        second = uuid4().hex
        apps.submit(*TEAM, grant, *MEMBER, HANDLE, second, previous=self.request, result_dm=True)
        apps.withdraw(10, *MEMBER, second)
        self.assertRaises(ValueError, apps.decide, *TEAM, grant, second, True, applicant=MEMBER)
        with patch.object(apps, 'time') as clock:
            clock.time.return_value = 9999999999
            self.assertEqual(apps.mine(10, *MEMBER), [])
        with connect_sqlite(self.path) as db:
            self.assertEqual(db.execute('SELECT * FROM community_result_dm_consent').fetchall(), [])
