"""Whole-message LFG grammar. Only return game presets, counts and fixed labels."""
from dataclasses import dataclass
import re

from core.squad_modes import DOUBLE_UP, PLAN_MODES, TFT
from features.squad_game_chat import ALIASES, TIME, TITLES


@dataclass(frozen=True)
class NaturalIntent:
    mode: str
    missing: int | None = None
    beginner: bool = False
    detail: str | None = None
    no_mic: bool = False


FC = 'EA SPORTS FC'
APEX = 'Apex Legends'
# Extend only the natural grammar. The older exact-match rules are unchanged.
EXTRA = {
    FC: {'Clubs 球會': ('clubs', 'club', '球會', '打clubs', '踢clubs', '踢球會', '打球會', '踢club'),
         'Clubs Rush': ('打clubsrush', '踢clubsrush'), 'UT Rush': ('打utrush', '踢utrush'),
         '合作賽季': ('踢合作賽季',), '友誼賽': ('踢友誼賽',)},
    'Helldivers 2': {'收集樣本': ('刷下樣本', '刷點樣本', '刷一下樣本', '撿樣本', '執樣本')},
    'The First Descendant': {'任務推進': ('推下主線', '跑主線', '過主線')},
    'Monster Hunter': {'任務求援': ('打下龍', '打下魔物', '打獵', '狩獵魔物')},
    'GTA': {'搶劫任務': ('開搶劫', '做搶劫', '打搶劫任務', '打下搶劫')},
    APEX: {'積分聯賽': ('打下rank', '爬分', '打天梯', '積分場', '排位賽', '打積分場', '打排位賽', '打積分賽', '積分賽', 'ranked')},
    'Where Winds Meet': {'多人挑戰': ('刷本', '刷副本', '打下本', '打多人挑戰'), '探索': ('跑下圖',)},
    'Battlefield 6': {'征服': ('打下征服', '征服模式'), '突破': ('打下突破', '突破模式')},
    'Delta Force': {'烽火地帶': ('摸下金', '打烽火地帶'), '全面戰場': ('打下戰場',)},
    TFT: {DOUBLE_UP: ('打雙人搭檔', '打doubleup', '打雙排')},
}
TITLES_HERE = {**TITLES, FC: ('fc', 'fc27', 'easportsfc27'),
               'NBA 2K': ('2k',), 'NBA 2K27': ('2k27', '2k', 'nba2k')}
MATERIALS = ('刷下素材', '刷下材料', '刷點素材', '刷點材料', '刷一下素材', '刷一下材料')


def topics(game):
    result = dict(ALIASES.get(game, {}))
    for mode in PLAN_MODES[game]:
        key = mode.replace(' ', '').casefold()
        result[key] = mode
        if game in ('NBA 2K', 'NBA 2K27'):
            result['打' + key] = mode
        for alias in EXTRA.get(game, {}).get(mode, ()):
            result[alias] = mode
        if mode == '收集素材':
            result.update(dict.fromkeys(MATERIALS, mode))
    return result


TOPICS = {game: topics(game) for game in TITLES_HERE}
NUMBERS = {**dict(zip('一二三四五六七八九十', range(1, 11))), '兩': 2}
RANK = r'(?:銅牌|青銅|銀牌|白銀|金牌|黃金|白金|鉑金|鑽石|大師|頂獵)'
RANK_NAMES = {'青銅': '銅牌', '白銀': '銀牌', '黃金': '金牌', '鉑金': '白金'}
# A request to be guided is distinct from offering to guide other players.
ASK = r'(?:有[冇無]人|有沒有人|有人|有冇隊友|有沒有隊友|邊個|誰|要不要)'
HELP = (r'(?:(?:有冇|有無|有沒有|有)(?:人|大佬|大大|高手|師兄)(?:願意|可以|可唔可以|肯|能)?'
        r'帶(?:下我|一下我|一帶我|我一下|我|下|一下)?|求(?:大佬|大大|高手)?帶(?:我)?)')
TOGETHER = r'(?:一齊|一起|一同)'
VACANCY = (r'(?:仲|還|尚)?(?:欠|缺|差)(?:(?P<keeper>(?:一|1)?(?:位|個|名)?(?:龍門|門將|守門員|gk))'
           r'|(?P<count>[1-9][0-9]?|[一二兩三四五六七八九十])(?:人|個人|個|位|名)?|(?P<one>個人))')
REQUEST = re.compile(
    rf'(?:(?P<lead_help>{HELP})(?!新手)|(?P<invite>{ASK}(?:想|要|嚟|來|願意)?{TOGETHER}?)|我?想)?'
    rf'(?P<topic>[^，,。!?！？]+?)(?:[，,]我?(?P<tier>{RANK}))?'
    rf'(?:[，,]?(?:(?P<help>{HELP})|(?P<join>{ASK}(?:要|想)?{TOGETHER}(?:玩|打|來|嚟)?|求隊友|找隊友|搵隊友)'
    rf'|{VACANCY}))?(?:嗎|呀|啊|呢|嘛|嗎啊)?[?？!！。]*')
QUESTION = re.compile(r'有[冇無]|有沒有|邊個|誰|要不要|嗎|[?？]|求帶|求大佬帶|求大大帶|求高手帶|[求搵找]隊友')


def apex_rank(topic, missing):
    """Only an exact tier before/after the ranked mode, or a named tier lobby."""
    if match := re.fullmatch(rf'(打)?({RANK})(場)?', topic):
        if match[1] or match[3] or missing:
            return '積分聯賽', match[2]
        return topic, None
    if match := re.fullmatch(rf'(?:我|打)?({RANK})(?:場)?(.+)', topic):
        return match[2], match[1]
    if match := re.fullmatch(rf'(.+?)(?:我)?({RANK})', topic):
        return match[1], match[2]
    return topic, None


def natural_intent(text, game):
    """Input is whitespace-normalized by the chat entry. Reject stray clauses."""
    if not isinstance(text, str) or not 0 < len(text) <= 60 or not isinstance(game, str) or game not in TOPICS:
        return None
    text = text.casefold()
    body = re.sub(rf'^{TIME}[，,]?', '', text)
    quiet = re.search(r'[，,](?:我)?(?:無咪|冇咪|不開麥|唔開咪|只能聽|只聽)[?？!！。]*$', body)
    if quiet:
        body = body[:quiet.start()]
    match = REQUEST.fullmatch(body)
    if not match:
        return None
    missing = None
    if count := match['count']:
        missing = int(count) if count.isascii() else NUMBERS[count]
    elif match['keeper'] or match['one']:
        missing = 1
    beginner = bool(match['lead_help'] or match['help'])
    if not missing and not (QUESTION.search(text) and (beginner or match['invite'] or match['join'])):
        return None

    topic = match['topic'].removeprefix('玩')
    if topic not in TOPICS[game]:
        titles = (*TITLES_HERE[game], game.replace(' ', '').casefold())
        without_verb = topic.removeprefix('打')
        title = max((t for t in titles if without_verb.startswith(t)), key=len, default='')
        if title:
            topic = without_verb[len(title):].removeprefix('玩')
    detail = None
    if game == APEX:
        topic, rank = apex_rank(topic, missing)
        if rank and match['tier']:
            return None
        rank = rank or match['tier']
        detail = RANK_NAMES.get(rank, rank)
    elif match['tier']:
        return None
    mode = TOPICS[game].get(topic)
    if not mode or (mode == DOUBLE_UP and missing not in (None, 1)):
        return None
    if detail and mode != '積分聯賽':
        return None
    if match['keeper']:
        if game != FC or mode != 'Clubs 球會':
            return None
        detail = '守門員'
    return NaturalIntent(mode, missing, beginner, detail, bool(quiet))
