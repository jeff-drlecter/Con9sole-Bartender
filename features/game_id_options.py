"""Private ID recommendations. Never infer the player's platform or lookup rights."""
import re
from dataclasses import dataclass

from core import squad_modes


@dataclass(frozen=True)
class Field:
    label: str
    hint: str
    pattern: str


# Structure checks only. Preserve spelling, case, leading zeros and suffixes.
_NAME = r'[\w-][\w \-]{0,31}(?:#[\w-]{1,12})?'
FIELDS = {
    'xbox': Field('Xbox Gamertag', '請複製完整玩家代號，保留數字後綴', _NAME),
    'hunter': Field('Hunter ID', '請複製獵人 ID，保留大小寫，請勿填大廳 ID', r'[A-Za-z0-9]{3,24}'),
    'wwm': Field('燕雲十六聲 UID', '請填角色的數字 ID', r'[0-9]{1,24}'),
    'delta': Field('Delta Force UID', '請填遊戲內的數字 UID', r'[0-9]{1,24}'),
    'tfd': Field('第一繼承者遊戲名稱', '請複製遊戲內完整名稱，保留後綴', _NAME),
    'nba': Field('NBA 2K 遊戲內名稱', '請複製社交頁的玩家名稱，請勿填登入資料', _NAME),
    'rockstar': Field('Rockstar 暱稱', '請填 GTA Online 的 Rockstar 暱稱', r'[A-Za-z0-9_-]{2,32}'),
}


def validate(key, value):
    field = FIELDS[key]
    if not re.fullmatch(field.pattern, value) or not any(c.isalnum() for c in value):
        raise ValueError(field.hint + '。')
    return value


TEMP = 'hd2'
TEMP_LABEL = '絕地戰兵 2 本局好友碼'


@dataclass(frozen=True)
class Recommendation:
    keys: tuple[str, ...] = ()
    hint: str = ''
    default: str | None = None


FC = Recommendation(('ea', 'psn', 'xbox'), '請先確認遊戲版本、主機世代及模式。', 'ea')
NBA = Recommendation(('psn', 'xbox', 'steam', 'nba'), '請先確認版本。2K27 主機組為 PS5 與 Xbox Series X/S，電腦組為 Steam 與 Xbox on PC。')
GTA = Recommendation(('psn', 'xbox'), '請先確認版本及主機平台。')
GAMES = {
    'fc': FC, 'fc27': FC, '2k': NBA, '2k27': NBA,
    'tft': Recommendation(('riot',), '請保留 #標籤，另行確認區服。', 'riot'),
    'Monster Hunter': Recommendation(('hunter', 'psn', 'xbox', 'steam'), '跨平台請用獵人 ID，注意大小寫。', 'hunter'),
    'Where Winds Meet': Recommendation(('wwm',), '請確認雙方的版本及區服。', 'wwm'),
    'Delta Force': Recommendation(('delta',), '請確認發行版本及區服。', 'delta'),
    'The First Descendant': Recommendation(('tfd',), '請從社交頁複製完整的玩家名稱。', 'tfd'),
    'Apex Legends': Recommendation(('ea',), '請用 EA Public ID。', 'ea'),
    'Battlefield 6': Recommendation(('ea', 'psn', 'xbox'), '跨平台建議使用 EA ID。', 'ea'),
    'Helldivers 2': Recommendation((TEMP, 'steam', 'psn', 'xbox'), '從遊戲社交頁產生好友碼，僅供本次交換，不存入會員卡。', TEMP),
    'GTA': GTA, 'GTA VI': GTA,
    'GTA V': Recommendation(('rockstar', 'psn', 'xbox'), 'PC 玩家請先確認 Legacy 或 Enhanced 版本。'),
}
GAMES.update({label: GAMES[key] for key, label in squad_modes.GAME_LABELS.items() if key in GAMES})


def recommend(channel, session):
    game = squad_modes.voice_profile(channel, session)
    # Generic GTA category does not identify the edition.
    if game == 'GTA' and session.get('game') == 'GTA V':
        game = 'GTA V'
    return GAMES.get(game or session.get('game') or session.get('profile'), Recommendation())
