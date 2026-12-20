"""Synthetic roster, private applications and stale UI actions. No network."""
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from core.stream_applications import admin_remove, bind, cancel, leave, owned, review, submit
from core.twitch_alerts import MAX_STREAMERS, AlertStore, default_state, transition


class Applications(unittest.TestCase):
    def setUp(self):
        self.s = default_state()
        self.entries = self.s['entries']

    def apply(self, name='one', uid=11, twitch_id='100', old='', **details):
        fields = dict(display='示例', games='足球', language=' 廣東話 ', bio='測試簡介')
        fields.update(details)
        return submit(self.s, uid, name, twitch_id=twitch_id, old=old, **fields)

    def approve(self, group='member'):
        app = self.apply()
        review(self.s, 11, app['id'], group)
        return self.entries['one']

    def refused(self, fn, *args, **kwargs):
        before = deepcopy(self.s)
        with self.assertRaises(ValueError):
            fn(*args, **kwargs)
        self.assertEqual(before, self.s)

    def test_restart_and_approval_only_adds_silent_baseline(self):
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'state.sqlite3'
            store = AlertStore(path)
            store.add('other', 'partner')
            self.s = store.state
            old = deepcopy(self.s)
            app = self.apply('https://www.twitch.tv/ONE/', games='', bio='')
            self.assertEqual(self.s['entries'], old['entries'])
            self.assertEqual(app['language'], '廣東話')
            self.assertEqual(owned(self.s, 11), '')
            store.save()
            store = AlertStore(path)
            self.s = store.state
            self.assertEqual(review(self.s, 11, app['id'], 'partner')['status'], 'approved')
            store.save()
            new = AlertStore(path)
            row = new.state['entries']['one']
            self.assertTrue(row['self_applied'] and row['binding_id'] and row['enabled'])
            self.assertEqual((row['owner_id'], row['group'], row['twitch_id']), (11, 'partner', '100'))
            self.assertNotIn('bio', row)
            receipt = new.state['applications']['11']
            self.assertEqual(receipt['login'], 'one')
            for key in ('bio', 'language', 'games', 'display'):
                self.assertFalse(receipt[key])
            self.assertEqual(transition(row, {'id': 'live'}), 'baseline')
            self.assertEqual(new.state['entries']['other'], old['entries']['other'])
            for key in old.keys() - {'entries'}:
                self.assertEqual(old[key], new.state[key])
            self.refused(review, self.s, 11, app['id'], 'member')

    def test_fields(self):
        for values in (dict(language='  '), dict(display=''), dict(games='x' * 81), dict(bio='x' * 101),
                       dict(display='x' * 101), dict(language='x' * 41), dict(twitch_id=''), dict(uid=0)):
            self.refused(self.apply, **values)
        self.refused(self.apply, 'https://example.com/')
        self.apply(games='x' * 80, bio='x' * 100, display='x' * 100, language='x' * 40)

    def test_duplicate_pending_and_approved_by_login_or_twitch_id(self):
        app = self.apply()
        for stage in ('pending', 'approved'):
            self.assertEqual(app['status'], stage)
            self.refused(self.apply, 'One', 22, '200')
            self.refused(self.apply, 'two', 22, '100')
            self.refused(self.apply, 'two', 11, '200')
            if stage == 'pending':
                review(self.s, 11, app['id'], 'member')
        self.refused(self.apply, 'one', old='one')
        self.refused(self.apply, 'two', 22, '200', old='one')

    def test_changes_replacement_rejection_and_wrong_review(self):
        first = self.apply()['id']
        self.refused(review, self.s, 11, first, 'admin')
        self.refused(review, self.s, 22, first, 'partner')
        self.assertEqual(review(self.s, 11, first, 'changes')['status'], 'changes')
        self.refused(review, self.s, 11, first, 'member')
        second = self.apply()['id']
        self.assertNotEqual(first, second)
        self.refused(review, self.s, 11, first, 'rejected')
        rejected = review(self.s, 11, second, 'rejected')
        self.assertEqual(rejected['status'], 'rejected')
        self.assertFalse(any(v for k, v in rejected.items() if k not in ('id', 'status')))
        self.assertFalse(self.entries)
        self.refused(review, self.s, 11, second, 'partner')

    def test_capacity_checked_again_at_approval_but_rename_fits(self):
        self.approve()
        self.entries.update({str(i): {'group': 'member'} for i in range(MAX_STREAMERS - 2)})
        app = self.apply('two', 22, '200')
        self.entries['last'] = {'group': 'partner'}
        self.refused(review, self.s, 22, app['id'], 'member')
        self.refused(self.apply, 'three', 33, '300')
        rename = self.apply('renamed', old='one')
        review(self.s, 11, rename['id'], 'partner')
        self.assertEqual(len(self.entries), MAX_STREAMERS)
        self.assertEqual(owned(self.s, 11), 'renamed')

    def test_change_uses_new_group_preserves_pause_resets_delivery_and_binding(self):
        row = self.approve()
        row.update(initialized=True, last_check=567, stream_id='live', stream={'id': 'live'},
                   message_id=99, message_channel=102, pending={'stream': {'id': 'next'}})
        before = deepcopy(row)
        app = self.apply('two', twitch_id='200', old='one')
        self.assertEqual(row, before)
        row.update(group='partner', enabled=False)
        review(self.s, 11, app['id'], 'member')
        self.assertNotIn('one', self.entries)
        new = self.entries['two']
        self.assertEqual((new['group'], new['enabled'], new['twitch_id']), ('member', False, '200'))
        self.assertTrue(new['self_applied'])
        self.assertNotEqual(row['binding_id'], new['binding_id'])
        self.assertEqual(transition(new, {'id': 'live'}), 'baseline')
        for key in ('stream', 'stream_id', 'message_id', 'message_channel', 'pending', 'last_check'):
            self.assertFalse(new.get(key))

    def test_withdrawal_and_older_removal_buttons_are_scoped(self):
        row = self.approve()
        token = row['binding_id']
        first = self.apply('two', old='one')['id']
        self.refused(cancel, self.s, 22, '', first)
        cancel(self.s, 11, '', first)
        self.assertEqual(self.entries, {'one': row})
        self.assertEqual(self.s['applications']['11']['status'], 'cancelled')
        second = self.apply('two', old='one')['id']
        self.refused(cancel, self.s, 11, 'one', '', binding_id=token)
        self.refused(cancel, self.s, 11, 'one', first, binding_id=token)
        self.refused(cancel, self.s, 11, 'one', second, binding_id='old')
        self.refused(cancel, self.s, 22, 'one', '', binding_id=token)
        cancel(self.s, 11, 'one', second, binding_id=token)
        self.assertFalse(self.entries)
        self.refused(review, self.s, 11, second, 'member')
        current = self.approve()
        self.refused(cancel, self.s, 11, 'one', '', binding_id=token)
        cancel(self.s, 11, 'one', '', binding_id=current['binding_id'])
        self.assertFalse(self.entries)

    def test_manual_binding_never_claims_or_overwrites_other_listings(self):
        self.entries.update(one={'group': 'partner', 'stream': {'user_id': '100'}}, two={'group': 'member'})
        self.refused(self.apply, 'renamed')
        self.refused(bind, self.s, 'one', 11, twitch_id='200')
        self.refused(bind, self.s, 'two', 11, twitch_id='100')
        app = self.apply('three', 11, '300')
        self.refused(bind, self.s, 'one', 11)
        self.refused(bind, self.s, 'two', 22, twitch_id='300')
        review(self.s, 11, app['id'], 'changes')
        self.refused(bind, self.s, 'one', 11)
        cancel(self.s, 11, '', app['id'])
        bind(self.s, 'one', 11)
        self.refused(bind, self.s, 'one', 11)
        self.refused(bind, self.s, 'one', 22)
        self.refused(bind, self.s, 'two', 11)
        self.assertEqual(self.entries['two'], {'group': 'member'})

    def test_admin_removal_and_reassignment_invalidate_change(self):
        self.approve()
        app = self.apply('new', old='one')
        self.entries['one']['binding_id'] = 'rebound'
        self.refused(review, self.s, 11, app['id'], 'partner')
        admin_remove(self.s, 'one')
        self.assertEqual(app['status'], 'cancelled')
        self.assertFalse(app['bio'])
        self.entries['one'] = {'group': 'member'}
        bind(self.s, 'one', 11)
        self.refused(review, self.s, 11, app['id'], 'member')

    def test_conflicting_admin_add_after_submit(self):
        app = self.apply()
        self.entries['other'] = {'group': 'member', 'twitch_id': '100'}
        self.refused(review, self.s, 11, app['id'], 'member')
        admin_remove(self.s, 'other')
        self.entries['one'] = {'group': 'partner'}
        self.refused(review, self.s, 11, app['id'], 'member')
        admin_remove(self.s, 'one')
        self.refused(review, self.s, 11, app['id'], 'member')

    def test_leave_pauses_self_application_and_revokes_old_confirmations(self):
        self.assertFalse(leave(self.s, 11))
        row = self.approve('partner')
        token = row['binding_id']
        row.update(show_on_card=True, initialized=True, last_check=987, pending={'stream': {}})
        app = self.apply('two', old='one')
        self.assertTrue(leave(self.s, 11))
        self.assertEqual(owned(self.s, 11), 'one')
        self.assertFalse(row['show_on_card'])
        self.assertFalse(row['enabled'] or row['pending'] or row['initialized'] or row['last_check'])
        self.refused(review, self.s, 11, app['id'], 'member')
        self.refused(cancel, self.s, 11, 'one', '', binding_id=token)

    def test_leave_manual_partner_only_unlinks_even_after_change(self):
        self.entries['one'] = {'group': 'partner', 'enabled': True, 'show_on_card': True}
        bind(self.s, 'one', 11)
        self.assertFalse(self.entries['one']['show_on_card'])
        self.entries['one']['show_on_card'] = True
        app = self.apply('two', old='one')
        review(self.s, 11, app['id'], 'partner')
        row = self.entries['two']
        self.assertFalse(row['show_on_card'])
        row.update(initialized=True, last_check=456, pending={'stream': {'id': 'live'}})
        expected = {k: v for k, v in row.items() if k not in ('binding_id', 'owner_id')}
        row['show_on_card'] = True
        self.assertTrue(leave(self.s, 11))
        self.assertEqual(row, dict(expected, owner_departed=True))
        self.assertFalse(owned(self.s, 11))
        self.assertFalse(leave(self.s, 11))
        bind(self.s, 'two', 22)
        self.assertNotIn('owner_departed', row)

    def test_leave_before_review_scrubs_application_and_frees_login(self):
        app = self.apply()
        self.assertTrue(leave(self.s, 11))
        self.assertFalse(leave(self.s, 11))
        self.assertEqual(app['status'], 'cancelled')
        self.assertFalse(app['login'] or app['bio'] or app['twitch_id'])
        self.refused(review, self.s, 11, app['id'], 'partner')
        self.apply(uid=22)

    def test_legacy_pending_identity_blocks_alias(self):
        self.entries['legacy'] = {'group': 'partner', 'pending': {'stream': {'user_id': '100'}}}
        self.entries['unbound'] = {'group': 'member'}
        self.refused(self.apply, 'alias')
        self.refused(bind, self.s, 'unbound', 11, twitch_id=' 100 ')
        self.refused(bind, self.s, 'unbound', 11, twitch_id=100)
