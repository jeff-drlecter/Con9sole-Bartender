"""Pure, offline invitation grammar across the approved game sections."""
import unittest

from core.squad_modes import DOUBLE_UP, PLAN_MODES, TFT
from features.squad_game_chat import ALIASES, GATHER_ROUTES, mode_intent
from features.squad_natural import NaturalIntent, natural_intent


class NaturalInvites(unittest.TestCase):
    def assert_intent(self, text, game, mode, missing=None, beginner=False, detail=None):
        self.assertIn(mode, PLAN_MODES[game])
        self.assertEqual(natural_intent(text.replace(' ', ''), game),
                         NaturalIntent(mode, missing, beginner, detail), (game, text))

    def test_hk_and_tw_invites_by_game(self):
        examples = {
            'Helldivers 2': ('今晚想刷下樣本，有冇人一齊', '有人要一起撿樣本嗎？', '收集樣本'),
            'The First Descendant': ('今晚有冇人一齊推下主線', '有人想一起過主線嗎？', '任務推進'),
            'Monster Hunter': ('今晚想打下龍，搵隊友', '想狩獵，有人一起玩嗎？', '任務求援'),
            'GTA': ('有冇人一齊開搶劫', '想打搶劫任務，有沒有人一起？', '搶劫任務'),
            'Apex Legends': ('而家有冇人打下 Rank', '有人要一起爬分嗎？', '積分聯賽'),
            'Where Winds Meet': ('今晚想打下本，有冇人一齊', '有人想一起刷副本嗎？', '多人挑戰'),
            'Battlefield 6': ('有冇人打下征服', '有人一起玩征服模式嗎？', '征服'),
            'Delta Force': ('今晚有冇人摸下金', '想打烽火地帶，有人一起嗎？', '烽火地帶'),
            TFT: ('今晚有冇人打 TFT 雙人搭檔', '有人一起玩 Double Up 嗎？', DOUBLE_UP),
            'EA SPORTS FC': ('今晚有冇人踢 Clubs', '有人要一起打球會嗎？', 'Clubs 球會'),
            'NBA 2K27': ('而家有冇人打 2K REC', '有人要一起玩 REC 嗎？', 'REC'),
        }
        self.assertEqual(set(examples), {game for _, _, game in GATHER_ROUTES.values()} |
                         {'EA SPORTS FC', 'NBA 2K27'})
        for game, (hk, tw, mode) in examples.items():
            for text in (hk, tw):
                self.assert_intent(text, game, mode)

    def test_help_requests_only_not_an_assumption_about_skill(self):
        for game in ('Monster Hunter', 'The First Descendant'):
            for text in ('今晚想刷下素材，有冇大佬帶', '今晚想刷素材，有人可以帶我嗎？',
                         '今晚有人願意帶我刷一下材料嗎？', '想刷材料，求帶！'):
                self.assert_intent(text, game, '收集素材', beginner=True)
        self.assert_intent('有冇人一齊刷下素材？', 'Monster Hunter', '收集素材')
        self.assert_intent('今晚有冇人帶新手？', 'Monster Hunter', '新手同行')

    def test_vacancy_numbers_and_specific_position(self):
        self.assert_intent('TFT 雙人搭檔差一位', TFT, DOUBLE_UP, 1)
        self.assert_intent('今晚有冇人打 Clubs，欠個龍門', 'EA SPORTS FC', 'Clubs 球會', 1, detail='守門員')
        self.assert_intent('今晚踢 Clubs 還缺一位門將', 'EA SPORTS FC', 'Clubs 球會', 1, detail='守門員')
        for edition in ('NBA 2K', 'NBA 2K27'):
            self.assert_intent('今晚REC差一個', edition, 'REC', 1)
            self.assert_intent('今晚打 REC 仲差兩個人！', edition, 'REC', 2)
        self.assert_intent('今晚打征服缺12人', 'Battlefield 6', '征服', 12)

    def test_apex_only_returns_fixed_rank_details(self):
        for text in ('今晚Apex金牌排位差一個', '今晚金牌場欠一人', '今晚打 Rank，黃金，差一位'):
            self.assert_intent(text, 'Apex Legends', '積分聯賽', 1, detail='金牌')
        self.assert_intent('今晚有冇人打金牌', 'Apex Legends', '積分聯賽', detail='金牌')
        self.assert_intent('有冇人一齊打Rank，我白金？', 'Apex Legends', '積分聯賽', detail='白金')
        self.assert_intent('有沒有人一起打鑽石場？', 'Apex Legends', '積分聯賽', detail='鑽石')

    def test_silence_for_unrelated_sections_and_unsupported_combinations(self):
        for game, text in (
            ('EA SPORTS FC', '今晚有冇波'), ('Apex Legends', '今晚有冇人打金'),
            ('GTA', '今晚想刷下素材，有冇大佬帶'), ('Apex Legends', 'TFT雙人搭檔差一位'),
            ('Monster Hunter', '今晚TFD刷素材差一位'), ('The First Descendant', '今晚MH刷素材缺1位'),
            (TFT, '雙人搭檔差兩個'), (TFT, '雙排欠0人'), (TFT, '今晚有冇人打Rank，我金牌'),
            ('NBA 2K', 'CrewHQ差一位'), ('NBA 2K27', 'REC欠個龍門'),
            ('EA SPORTS FC', 'UTRush欠個龍門'), ('EA SPORTS FC', 'Clubs欠兩個龍門'),
            ('Apex Legends', '有冇人金牌？'), ('Apex Legends', '金牌打一般缺1人'), ('Apex Legends', '金牌排位，我白金差一位'),
            ('Apex Legends', '今晚有冇人打Rank，我叫小明'), ('Apex Legends', '今晚TFT排位差一位'),
            ('NBA 2K', 'REC差100個'), ('NBA 2K27', 'REC差-1個'), (None, 'REC差一個'),
        ):
            self.assertIsNone(natural_intent(text, game), (game, text))

    def test_whole_message_only_and_no_changes_to_legacy_aliases(self):
        for game, mode in (('Monster Hunter', '刷下素材'), ('EA SPORTS FC', '打Clubs'),
                           ('NBA 2K27', 'REC'), (TFT, '雙人搭檔'), ('Apex Legends', '打Rank')):
            for text in (f'佢話今晚{mode}差一個', f'「今晚有冇人{mode}」', f'昨晚{mode}差一位',
                         f'今晚唔想{mode}，有冇人一齊', f'今晚有人{mode}', f'今晚想{mode}',
                         f'今晚有冇人{mode}直播', f'有人實況{mode}嗎？', f'今晚有冇人{mode}，我不玩',
                         f'今晚有冇人{mode}教學', f'{mode}差一位\n算了', f'今晚有冇人{mode}？' + '!' * 60):
                self.assertIsNone(natural_intent(text, game), (game, text))
        self.assertIsNone(natural_intent(None, TFT))
        self.assertIsNone(mode_intent('今晚有冇人打Clubs', 'EA SPORTS FC'))
        self.assertIsNone(mode_intent('今晚有冇人刷下素材', 'Monster Hunter'))
        self.assertNotIn('刷下素材', ALIASES['Monster Hunter'])
