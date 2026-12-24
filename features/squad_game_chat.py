"""Approved text-only recruiting destinations. Never configure voice or subscriptions."""
import re
from typing import NamedTuple

from core.channel_names import squad_chat_label
from core.squad_modes import DOUBLE_UP, PLAN_MODES, TFT

# text channel -> (category, slug, canonical game). No name-based discovery.
GATHER_ROUTES = {
    1205604775089938483: (1205604624351109152, 'hd2', 'Helldivers 2'),
    1279062114429833218: (1279061593459654676, 'tfd', 'The First Descendant'),
    1345409820802547794: (1464936604907864184, 'mh', 'Monster Hunter'),
    1460576849741611116: (1460576811564929145, 'gta', 'GTA'),
    1464858702065696882: (1464858661321965643, 'apex', 'Apex Legends'),
    1564316427341664306: (1440622022227922994, 'wwm', 'Where Winds Meet'),
    1564316495046246490: (1433362442808725504, 'bf', 'Battlefield 6'),
    1564316531129589810: (1409812211613958184, 'df', 'Delta Force'),
    1580883346966183936: (1580883344453931161, 'tft', TFT),
}

# These two still need the administrator's live routing configuration.
SPORTS = {
    1564314780989268048: (1395299532904075386, 'fc', 'EA SPORTS FC'),
    1564314696855724033: (1415844389393010831, '2k', 'NBA 2K'),
}


def excluded_chat_category(channel):
    title = getattr(getattr(channel, 'category', None), 'name', '')
    return isinstance(title, str) and any(word in title.casefold() for word in (
        '封存', '存檔', '隱藏區域', '模板', '測試', 'sample-template', 'sandbox', 'test'))


class ChatIdentity(NamedTuple):
    destination: tuple[int, int | None, str]
    label: str


def chat_identity(channel):
    # Snapshot scalar values before a private preview, not a mutable cached channel.
    name = getattr(channel, 'name', '')
    label = squad_chat_label(name) if isinstance(name, str) else ''
    if not label:
        return None
    return ChatIdentity((channel.id, getattr(channel, 'category_id', None), name.rpartition('-')[0]), label)


def carry_chat(view, initial):
    # Retain a new-name route through every step, even after a legitimate rollback.
    if initial and initial.label == '聊天組隊':
        view.initial_chat = initial
    return view


def game_chat_destination(channel):
    """Keep legacy discovery, but never offer a new-name lookalike by suffix alone."""
    label = squad_chat_label(channel.name)
    return label == '吹水組隊' or (label == '聊天組隊' and bool(routed_chat_label(channel)))


def routed_chat_label(channel, slug=None):
    """For pinned destinations, the game prefix and parent must still match the ID."""
    cid = getattr(channel, 'id', None)
    route = GATHER_ROUTES.get(cid) or SPORTS.get(cid)
    if not route:
        return ''
    parent, expected, _ = route
    if channel.category_id != parent or (slug is not None and slug != expected):
        return ''
    label = squad_chat_label(channel.name, expected)
    if label == '聊天組隊' and excluded_chat_category(channel):
        return ''
    return label


def approved_chat(channel, routes, game):
    expected = GATHER_ROUTES.get(channel.id)
    category = str(channel.category_id)
    if expected is None:
        return routes.get(category) == channel.id and all(
            parent != channel.category_id for parent, _, _ in GATHER_ROUTES.values())
    return (game == expected[2] and bool(routed_chat_label(channel))
            and routes.get(category, channel.id) == channel.id
            and not any(k != category and v == channel.id for k, v in routes.items()))


# Only an invitation or a specific vacancy around a complete expression counts.
# Bare mode names, match commentary and questions about updates never recruit.
MODES = {
    'Helldivers 2': {'推進任務': ('推任務', '出任務', '打任務'), '收集樣本': ('刷樣本', '收樣本')},
    'The First Descendant': {'任務推進': ('推主線', '解任務'), '收集素材': ('刷素材', '刷材料')},
    'Monster Hunter': {'任務求援': ('狩獵', '打龍', '打魔物', '打救難', '打任務'),
                       '收集素材': ('刷素材', '刷材料'), '新手同行': ('帶新手',)},
    'GTA': {'搶劫任務': ('搶劫', '打搶劫', '打劫', '打劫案'), '差事': ('做差事', '跑差事')},
    'Apex Legends': {'積分聯賽': ('積分', '排位', '打排位', '打積分', 'rank', '打rank', '上分'),
                     '一般對戰': ('打一般', '打休閒', '打ng')},
    'Where Winds Meet': {'多人挑戰': ('打本', '打副本', '打團本', '打多人本'),
                         '探索': ('跑圖', '探索地圖')},
    'Battlefield 6': {'征服': ('打征服',), '突破': ('打突破',)},
    'Delta Force': {'烽火地帶': ('摸金', '打烽火', '烽火'), '全面戰場': ('打全面戰場', '打戰場')},
    TFT: {DOUBLE_UP: ('雙人搭檔', '雙人', '雙人模式', '雙排', 'doubleup', '打雙人', '玩雙人'),
          '積分對戰': ('打積分', '打排位', '排位', 'rank', '打rank'),
          '一般對戰／練習陣容': ('打一般', '練陣', '練陣容')},
}
ALIASES = {game: {re.sub(r'\s', '', alias).casefold(): mode
                  for mode in PLAN_MODES[game] for alias in (mode, *modes.get(mode, ()))}
           for game, modes in MODES.items()}
TITLES = {
    'Helldivers 2': ('hd2', '絕地戰兵2'), 'The First Descendant': ('tfd', '第一繼承者'),
    'Monster Hunter': ('mh', '魔物獵人', '魔物', 'monhunt'), 'GTA': ('gta', 'gtaonline'),
    'Apex Legends': ('apex',), 'Where Winds Meet': ('wwm', '燕雲', '燕雲十六聲'),
    'Battlefield 6': ('bf6', '戰地風雲6'), 'Delta Force': ('df', '三角洲', '三角洲行動'),
    TFT: ('tft', '戰棋', '聯盟戰棋'),
}
TIME = r'(?:今晚|而家|現在|等陣|等下|待會)'
INVITE = re.compile(TIME + r'?(?:有[冇無]人|有沒有人|有人(?:要|想|願意)?|邊個想|誰要|要不要|有冇隊友)'
                    r'(?:一齊|一起|一同|想唔想)?(?:玩)?(.+?)(?:嗎|嗎啊|呀|啊|呢)?[?？!！。]*')
VACANCY = re.compile(TIME + r'?(.+?)(?:仲|還)?(?:欠|缺|差)([1-9][0-9]?)(?:人|個|位)?[?？!！。]*')


def mode_intent(text, game):
    modes = ALIASES.get(game, {})
    if not modes:
        return None
    text = text.casefold()
    if match := re.fullmatch(TIME + r'(?:一齊|一起)?(?:玩)?(.+?)[?？]+', text):
        if mode := modes.get(match[1]):
            return mode, None
        if match[1] in TITLES[game]:
            return None, None
    if match := VACANCY.fullmatch(text):
        mode = modes.get(match[1])
        missing = int(match[2])
        if mode and (mode != DOUBLE_UP or missing == 1):
            return mode, missing
    if match := INVITE.fullmatch(text):
        # "今晚有人打本" can be a statement. Require a question cue.
        if not (re.search(r'有[冇無]|有沒有|邊個想|誰要|要不要|嗎|[?？]', text)):
            return None
        if match[1] in TITLES[game]:
            return None, None
        mode = modes.get(match[1])
        if mode:
            return mode, None
    return None
