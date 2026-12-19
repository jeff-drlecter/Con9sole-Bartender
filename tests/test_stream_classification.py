"""Synthetic Twitch profile responses and offline roster change rehearsals."""
from copy import deepcopy
import json
import unittest

from core.stream_classification import apply_preview, classify, preview, refresh_group, rollback_preview
from core.twitch_alerts import default_state


def row(twitch_id, group='partner', **fields):
    return {'twitch_id': twitch_id, 'group': group, 'revision': 'a' * 24,
            'enabled': True, 'pending': None, **fields}


def profile(twitch_id, login, display_name='家用夠の 測試'):
    return {'id': twitch_id, 'login': login, 'display_name': display_name}


class StreamClassificationTests(unittest.TestCase):
    def setUp(self):
        self.state = default_state()
        self.entries = self.state['entries']

    def test_display_name_prefix_is_exact(self):
        for name in ('家用夠の 測試', '家用夠の　測試', '家用夠の測試', '家用夠の',
                     '家用夠の' + '測' * 96):
            with self.subTest(name=name):
                self.assertEqual(classify(name), 'member')
        for name in ('家用狗の 測試', '家用够の 測試', '測試家用夠の', 'Other_Name'):
            with self.subTest(name=name):
                self.assertEqual(classify(name), 'partner')
        for name in ('', '   ', '\t', '家用夠の\n', ' 家用夠の測試', '　家用夠の測試',
                     '家用夠の' + '測' * 97, None, 123, {'display_name': '家用夠の'}):
            with self.subTest(name=name):
                self.assertIsNone(classify(name))

    def test_refresh_mutates_only_group_and_can_downgrade(self):
        self.entries['one'] = row('101', enabled=False, message_id=501, message_channel=50,
                                  stream_id='s1', stream={'user_id': '101', 'id': 's1'},
                                  pending={'stream': {'user_id': '101', 'id': 's2'}, 'channel': 50},
                                  verified_stream={'user_id': '101', 'id': 's1'},
                                  owner_id=12, binding_id='b' * 24, card_revision=5)
        expected = deepcopy(self.state)
        self.assertEqual(refresh_group(self.state, 'one', profile('101', 'one')), 'member')
        expected['entries']['one']['group'] = 'member'
        self.assertEqual(self.state, expected)
        self.assertEqual(refresh_group(self.state, 'one', profile('101', 'one', '其他暱稱')), 'partner')
        expected['entries']['one']['group'] = 'partner'
        self.assertEqual(self.state, expected)

    def test_refresh_fails_closed_on_missing_or_mismatched_identity(self):
        valid_user = profile('101', 'one')
        cases = [
            ({'one': row('101')}, None),
            ({'one': row('101')}, {'id': '101', 'login': 'one'}),
            ({'one': row('101')}, profile('101', 'one', ' ')),
            ({'one': row('101', 'member')}, profile('101', 'one', '　家用夠の測試')),
            ({'one': row('101')}, profile('101', 'other')),
            ({'one': row('101')}, profile('101', 'ONE')),
            ({'one': row('101')}, profile('102', 'one')),
            ({'one': row('101')}, profile(101, 'one')),
            ({'one': row('101', identity_issue=True)}, valid_user),
            ({'one': row('101', stream={'user_id': '102'})}, valid_user),
            ({'one': row('101', pending={'stream': {'user_id': '102'}})}, valid_user),
            ({'one': row('101', verified_stream={'user_id': '102'})}, valid_user),
            ({'one': row('101'), 'two': row('101')}, valid_user),
            ({'one': row('101'), 'two': row('', stream={'user_id': '101'})}, valid_user),
            ({'one': row('101'), ' ONE ': row('102')}, valid_user),
            ({'one': row('', stream={'user_id': '101'})}, valid_user),
            ({'one': row(101)}, valid_user),
            ({'one': row('0101')}, profile('0101', 'one')),
            ({'one': row('１０１')}, profile('１０１', 'one')),
            ({}, valid_user),
        ]
        for entries, user in cases:
            with self.subTest(entries=entries, user=user):
                self.state['entries'] = entries
                before = deepcopy(self.state)
                self.assertIsNone(refresh_group(self.state, 'one', user))
                self.assertEqual(self.state, before)

    def test_preview_covers_entire_roster_including_paused_and_offline(self):
        self.entries.update(
            manual=row('103', enabled=False),
            legacy=row('', enabled=False, stream={'user_id': '108'}),
            offline=row('101', 'member', stream_id=None, initialized=True,
                        owner_id=12, binding_id='b' * 24),
            unchanged=row('102'),
            unavailable=row('105', enabled=False, identity_issue=True),
            blank=row('107'),
            missing=row('104'),
            no_revision=row('106', revision=None),
        )
        requests = []

        def simulated_users(ids):
            requests.append(ids)
            return {'data': [profile('106', 'no_revision'), profile('101', 'offline', 'other'),
                             profile('103', 'manual'), profile('102', 'unchanged', '家用狗の'),
                             profile('107', 'blank', '')]}

        before = deepcopy(self.state)
        plan = preview(self.state, simulated_users)
        self.assertEqual(plan, preview(self.state, simulated_users))
        self.assertEqual(requests, [('101', '102', '103', '104', '106', '107')] * 2)
        self.assertEqual((plan.unchanged, plan.upgraded, plan.downgraded, plan.pending, plan.total),
                         (1, 1, 1, 5, 8))
        self.assertEqual([change.login for change in plan.changes], ['manual', 'offline'])
        self.assertEqual(self.state, before)

    def test_preview_uses_bounded_batches_and_marks_only_failed_batches_pending(self):
        for index in range(1, 102):
            self.entries[f'user{index}'] = row(str(1000 + index))
        requests = []

        def simulated_users(ids):
            requests.append(ids)
            if len(ids) == 100:
                raise TimeoutError
            return {'data': [profile('1101', 'user101')]}

        plan = preview(self.state, simulated_users)
        self.assertEqual([len(batch) for batch in requests], [100, 1])
        self.assertEqual((plan.upgraded, plan.pending, plan.total), (1, 100, 101))
        self.assertEqual(plan.changes[0].login, 'user101')

    def test_duplicate_profile_ids_or_logins_are_unresolved(self):
        self.entries.update(one=row('101'), two=row('102'), three=row('103'), four=row('104'))
        plan = preview(self.state, lambda _: {'data': [profile('101', 'one'), profile('101', 'one'),
                                                        profile('102', 'two'), profile('103', 'two'),
                                                        profile('104', 'four')]})
        self.assertEqual([change.login for change in plan.changes], ['four'])
        self.assertEqual(plan.pending, 3)

    def test_unusable_responses_do_not_change_groups(self):
        self.entries['one'] = row('101')
        before = deepcopy(self.state)
        responses = [
            None, {'status': 429}, {'data': {}}, {'data': [None]},
            {'data': [profile('101', 'one'), profile('201', 'other')]},
            {'data': [profile('101', 'other')]},
        ]
        for response in responses:
            with self.subTest(response=response):
                plan = preview(self.state, lambda _: response)
                self.assertEqual((plan.pending, plan.total), (1, 1))
                self.assertFalse(apply_preview(self.state, plan))
                self.assertEqual(self.state, before)

    def test_apply_and_rollback_are_group_only_and_idempotent_on_reload(self):
        self.entries['one'] = row('101', owner_id=12, binding_id='a' * 24)
        self.entries['two'] = row('102', 'member', enabled=False)
        self.state['applications'] = {'12': {'status': 'pending', 'twitch_id': '103'}}
        plan = preview(self.state, lambda _: {'data': [profile('101', 'one'), profile('102', 'two', 'other')]})
        applied = apply_preview(self.state, plan)
        self.assertEqual(applied, plan.changes)
        self.entries['one'].update(message_id=3, last_check=17,
                                   pending={'stream': {'user_id': '101'}, 'channel': 5})
        self.state['applications']['12']['status'] = 'cancelled'
        reloaded = json.loads(json.dumps(self.state))
        self.assertFalse(apply_preview(reloaded, plan))
        expected = deepcopy(reloaded)
        expected['entries']['one']['group'] = 'partner'
        expected['entries']['two']['group'] = 'member'
        self.assertEqual(rollback_preview(reloaded, applied), applied)
        self.assertFalse(rollback_preview(reloaded, applied))
        self.assertEqual(reloaded, expected)

    def test_apply_and_rollback_skip_stale_rows_and_do_not_resurrect_withdrawn_rows(self):
        other = deepcopy(self.state)
        self.entries.update(one=row('101'), two=row('102'), three=row('103'),
                            four=row('104', owner_id=14, binding_id='b' * 24))
        evidence = {'data': [profile(str(101 + index), name)
                             for index, name in enumerate(('one', 'two', 'three', 'four'))]}
        plan = preview(self.state, lambda _: evidence)
        other['entries'] = deepcopy(self.entries)
        del self.entries['one']
        self.entries['two']['twitch_id'] = '201'
        self.entries['three']['revision'] = 'b' * 24
        self.entries['four']['binding_id'] = None
        before = deepcopy(self.state)
        self.assertFalse(apply_preview(self.state, plan))
        self.assertEqual(self.state, before)
        applied = apply_preview(other, plan)
        self.assertEqual(applied, plan.changes)
        del other['entries']['one']
        other['entries']['two']['twitch_id'] = '201'
        other['entries']['three'].update(owner_id=13, binding_id='c' * 24)
        other['entries']['four']['group'] = 'partner'
        before = deepcopy(other)
        self.assertFalse(rollback_preview(other, applied))
        self.assertEqual(other, before)

    def test_rollback_excludes_a_row_already_changed_by_someone_else(self):
        self.entries['one'] = row('101')
        plan = preview(self.state, lambda _: {'data': [profile('101', 'one')]})
        self.entries['one']['group'] = 'member'
        receipt = apply_preview(self.state, plan)
        self.assertFalse(receipt)
        self.assertFalse(rollback_preview(self.state, receipt))
        self.assertEqual(self.entries['one']['group'], 'member')


if __name__ == '__main__':
    unittest.main()
