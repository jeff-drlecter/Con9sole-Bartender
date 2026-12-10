from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from features.squad_phrase_rules import PhraseRules, Conflict
from features.squad_chat_prompt import intent, Request


class RulesTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'rules.sqlite3'
        self.store = PhraseRules(self.path)

    def test_restart_scope_and_original_fallback(self):
        self.store.save(12, '一起踢？', 'ask')
        reopened = PhraseRules(self.path)
        self.assertEqual(reopened.resolve(' 一起 踢！', 12, intent), Request('ask'))
        self.assertIsNone(reopened.resolve('一起踢', 13, intent))
        self.assertEqual(reopened.resolve('今晚有位嗎？', 13, intent), Request('join'))
        self.assertEqual(reopened.resolve('今晚？', 13, lambda text: text), '今晚？')

    def test_disabled_override_builtin_and_global(self):
        self.store.save(0, '今晚有位嗎', 'join')
        self.store.save(12, '今晚有位嗎？', 'ask', enabled=False)
        self.assertIsNone(self.store.resolve('今晚有位嗎！', 12, intent))
        self.assertEqual(self.store.resolve('今晚有位嗎？', 13, intent), Request('join'))
        self.store.save(0, '今晚有位嗎', 'join', enabled=False, expected=1)
        self.store.save(12, '今晚有位嗎', 'ask', expected=1)
        self.assertIsNone(self.store.resolve('今晚有位嗎', 12, intent))

    def test_template_literal_fixed_missing_and_interest(self):
        self.store.save(0, '差{人數}位隊友', 'recruit')
        self.assertEqual(self.store.resolve('差12位隊友？', 12, intent), Request('recruit', 12))
        for count in ('0', '100', '01', '-1', '一', '.*'):
            self.assertIsNone(self.store.resolve('差'+count+'位隊友', 12, intent))
        self.store.save(12, '雙排缺人', 'recruit', 1)
        self.assertEqual(self.store.resolve('雙排缺人', 12, intent), Request('recruit', 1))
        self.store.save(12, '下次叫我', 'interest')
        self.assertEqual(self.store.resolve('下次叫我', 12, intent), Request('interest'))
        self.store.save(12, '.*', 'ask')
        self.assertIsNone(self.store.resolve('任意內容', 12, intent))

    def test_simultaneous_changes_no_lost_write(self):
        self.store.save(0, '一起玩', 'ask')
        def write(action):
            try:
                PhraseRules(self.path).save(0, '一起玩', action, expected=1)
                return True
            except Conflict:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(write, ['join', 'interest'])), [False, True])
        self.assertEqual(self.store.list()[0].revision, 2)
        with self.assertRaises(Conflict):
            self.store.save(0, '一起玩', 'ask')

    def test_template_collision_fails_closed(self):
        self.store.save(0, '差{人數}個', 'recruit')
        self.store.save(0, '差1個', 'ask')
        self.assertIsNone(self.store.resolve('差1個', 12, intent))
        self.store.save(12, '差1個', 'interest')
        self.assertEqual(self.store.resolve('差1個', 12, intent), Request('interest'))

    def test_reject_invalid_inputs_and_do_not_store_chat(self):
        for phrase, action, missing in [('@everyone','ask',None), ('x{code}','ask',None),
                ('x{人數}','ask',None), ('x{人數}','recruit',1), ('a','recruit',100),
                ('a','ask',1), ('a\nb','ask',None), ('a'*61,'ask',None)]:
            with self.assertRaises(ValueError):
                self.store.save(0, phrase, action, missing)
        self.store.resolve('普通私人對話', 12, intent)
        self.assertEqual(self.store.list(), [])
