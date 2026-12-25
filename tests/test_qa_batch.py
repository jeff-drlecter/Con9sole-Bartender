from copy import deepcopy
import unittest

from features.qa_layout import ACTIVE_CATEGORY_ID, GAME_ROLES, SAMPLE_IDS
from scripts.qa_batch import PAIRS, QA, catalog, digest, example, plan, restore, simulate


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.before = example()
        self.keys = list(PAIRS)
        self.a, self.b = self.keys[:2]
        self.spec = dict(guild_id=QA, order=[self.b, self.a])
        self.rows = catalog(self.before)

    def run_batch(self):
        old = deepcopy(self.before)
        preview = plan(self.before, self.spec)
        receipt = digest(preview)
        after = simulate(self.before, self.spec, receipt)
        self.assertEqual(self.before, old)
        self.assertEqual(plan(after, self.spec)['actions'], [])
        self.assertEqual(restore(after, self.before, self.spec, receipt), old)
        return after

    def test_all_games_and_untouched_slots(self):
        self.spec['order'] = self.keys[::-1]
        rows = catalog(self.run_batch())
        for pos, chat in enumerate(self.spec['order']):
            for cid in [chat, PAIRS[chat]]:
                self.assertEqual(rows[cid]['position'], pos)
                self.assertEqual(rows[cid]['id'], cid)
        self.spec['order'] = [self.keys[-1], self.keys[0]]
        rows = catalog(self.run_batch())
        self.assertEqual(rows[self.b], self.rows[self.b])

    def test_four_lanes_permissions_onboarding_and_restore(self):
        roles, options, games = {QA}, [], []
        for i, chat in enumerate(self.keys):
            hub = PAIRS[chat]
            role = str(GAME_ROLES[int(hub)])
            series = '880' if i == 0 else role
            roles.update((role, series))
            guide, updates, option = [str(offset + i) for offset in (100, 200, 300)]
            games.append(dict(chat=chat, role=series, updates=updates,
                              versions=[dict(role=role, hub=hub, guide=guide, option=option)]))
            options.append(dict(id=option, role_ids=[]))
            for cid, kind in ((guide, 15), (updates, 5)):
                self.before['channels'].append(dict(id=cid, guild_id=QA, position=i, type=kind,
                    parent_id=str(900 + kind), name='test' + cid, permission_overwrites=[]))
        for cid in ('905', '915'):
            self.before['channels'].append(dict(id=cid, guild_id=QA, position=3, type=4,
                                                name='QA', parent_id=None))
        self.before.update(roles=[dict(id=r, managed=False, permissions='0') for r in sorted(roles)],
                           onboarding=dict(guild_id=QA, prompts=[dict(options=options)]))
        self.spec.update(order=self.keys[::-1], games=games, permissions=True)
        result = self.run_batch()
        rows = catalog(result)
        self.assertEqual(len(plan(self.before, self.spec)['actions'][0]['after']), 40)
        self.assertEqual(result['onboarding']['prompts'][0]['options'][0]['role_ids'],
                         ['880', str(GAME_ROLES[int(PAIRS[self.a])])])
        for cid in (self.a, PAIRS[self.a], '100', '200'):
            self.assertEqual(rows[cid]['position'], 10)
            self.assertEqual(len(rows[cid]['permission_overwrites']), 2)
        self.assertEqual(rows['200']['permission_overwrites'][1]['id'], '880')
        self.assertNotEqual(rows['100']['permission_overwrites'][1]['id'], '880')

    def test_approval_and_restore_are_bound_to_entire_input(self):
        receipt = digest(plan(self.before, self.spec))
        changed = simulate(self.before, self.spec, receipt)
        catalog(changed)[self.a]['name'] = 'external edit'
        with self.assertRaises(ValueError):
            restore(changed, self.before, self.spec, receipt)
        for source, spec in [(changed, self.spec), (self.before, dict(self.spec, order=[self.a]))]:
            with self.assertRaises(ValueError):
                simulate(source, spec, receipt)

    def test_misplaced_chat_explicit_repair_keeps_permissions(self):
        row = self.rows[self.a]
        row['permission_overwrites'] = [{'id': '1234', 'type': 1, 'allow': '1024', 'deny': '0'}]
        destination = row['parent_id']
        row['parent_id'] = '700'
        self.before['channels'].append(dict(guild_id=QA, id='700', name='old', parent_id=None,
                                             position=10, type=4))
        with self.assertRaises(ValueError):
            plan(self.before, self.spec)
        self.spec.update(parents={self.a: destination}, names={self.a: 'fc-聊天組隊'})
        new = catalog(self.run_batch())[self.a]
        self.assertEqual(new['parent_id'], destination)
        self.assertEqual(new['permission_overwrites'], row['permission_overwrites'])
        self.assertEqual(new['name'], 'fc-聊天組隊')

    def test_reject_exceptions(self):
        for patch in (dict(guild_id='1'), dict(order=[]), dict(order=[self.a]*2),
                      dict(order=[str(next(iter(SAMPLE_IDS)))]), dict(permissions=True),
                      dict(names={self.a: self.rows[self.b]['name']}), dict(names={self.a:'@everyone'}),
                      dict(parents={self.a: str(ACTIVE_CATEGORY_ID)}), dict(names={PAIRS[self.a]:'rename'}),
                      dict(order=[self.b], games=[dict(chat=self.b, updates=self.a)])):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                plan(self.before, dict(self.spec, **patch))
        for field, value in [('guild_id', '1'), ('type', 4), ('position', 1), ('parent_id', '1')]:
            bad = deepcopy(self.before)
            catalog(bad)[self.a][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                plan(bad, self.spec)

    def test_repair_one_chat_cannot_occupy_a_sibling_slot(self):
        row = self.rows[self.a]
        parent = row['parent_id']
        self.before['channels'].append(dict(guild_id=QA, id='701', name='old', parent_id=None,
                                             position=20, type=4))
        row.update(parent_id='701', position=self.rows[self.b]['position'])
        spec = dict(guild_id=QA, order=[self.a], parents={self.a: parent})
        with self.assertRaisesRegex(ValueError, '排序位置'):
            plan(self.before, spec)
