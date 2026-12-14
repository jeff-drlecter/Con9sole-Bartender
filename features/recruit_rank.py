"""Dated, voluntary rank declarations. No lookup, skill gate or role writes."""
from datetime import datetime, timedelta, timezone
import re
import time

from core.squad_modes import DOUBLE_UP, TFT

HK = timezone(timedelta(hours=8))
RECENT = 30 * 86400
UNRANKED = '尚未定級'
TFT_TIERS = ('鐵牌', '銅牌', '銀牌', '金牌', '白金', '翡翠', '鑽石', '大師', '宗師', '菁英')
# Display label, selectable tiers, tiers with divisions, max division number.
LADDERS = {
    'solo': ('TFT 積分', TFT_TIERS, 7, 4),
    'duo': ('TFT 雙人搭檔', TFT_TIERS, 7, 4),
    'apex': ('Apex 積分', ('新手', '青銅', '白銀', '黃金', '白金', '鑽石', '大師', '頂尖獵殺者'), 6, 4),
    'ops': ('三角洲・烽火地帶', ('青銅', '白銀', '黃金', '鉑金', '鑽石', '黑鷹', '三角洲巔峰'), 6, 5),
    'war': ('三角洲・全面戰場', ('二等兵', '上等兵', '軍士長', '尉官', '校官', '將軍', '統帥'), 6, 5),
}
ROUTES = {TFT: {DOUBLE_UP: 'duo', '雙人搭檔': 'duo', 'Double Up': 'duo', '積分對戰': 'solo'},
          'Apex Legends': {'積分聯賽': 'apex'},
          'Delta Force': {'烽火地帶': 'ops', '全面戰場': 'war'}}


def ladder(game, mode):
    # Explicit presets, including platform-prefixed modes, never guess from free text.
    names = ROUTES.get(game, {})
    matches = {names[token.strip()] for token in re.split(r'[/／·｜|]', mode or '') if token.strip() in names}
    return matches.pop() if len(matches) == 1 else None


def declaration(key, tier, division='', season='', *, now=None):
    _, tiers, divided, maximum = LADDERS[key]
    if tier not in (*tiers, UNRANKED):
        raise ValueError('請選擇有效的排位。')
    if division and (division not in ('I', 'II', 'III', 'IV', 'V')[:maximum] or tier not in tiers[:divided]):
        raise ValueError('此排位不適用這個小級，請留空或重新選擇。')
    if season and not re.fullmatch(r'[1-9][0-9]{0,2}', season):
        raise ValueError('賽季請只填數字，例如 19，或留空。')
    return dict(ladder=key, tier=tier, division=division, season=season, at=time.time() if now is None else now)


def describe(rank, key, now=None):
    if not isinstance(rank, dict) or key not in LADDERS or rank.get('ladder') != key:
        return ''
    try:
        stamp = rank['at']
        if type(stamp) not in (int, float) or not 0 <= (time.time() if now is None else now) - stamp < RECENT:
            return ''
        if rank != declaration(key, rank['tier'], rank['division'], rank['season'], now=stamp):
            return ''
        date = datetime.fromtimestamp(stamp, HK).strftime('%d/%m')
    except (KeyError, ValueError, TypeError, OverflowError):
        return ''
    season = 'S' + rank['season'] + ' · ' if rank['season'] else ''
    return f"{season}{rank['tier']}{' ' + rank['division'] if rank['division'] else ''} · {date}"


def remember(state, guild, owner, rank):
    """Caller commits this index and the card snapshot in the same atomic JSON write."""
    key = rank['ladder']
    table = state.setdefault('recruit_ranks', {})
    row = f'{guild}/{owner}/{key}'
    if table.get(row, {}).get('at', 0) <= rank['at']:
        table[row] = rank


def member_lines(bot, guild, owner, now=None):
    # Both stores are swapped/written on the event loop. Read only this member's keys.
    getter = getattr(bot, 'get_cog', None)
    if not callable(getter):
        return []
    plans, cards = getter('SquadPlans'), getter('SquadCards')
    states = (getattr(getattr(plans, 'book', None), 'state', None), getattr(cards, 'state', None))
    lines = []
    for key, (label, *_) in LADDERS.items():
        ranks = [state.get('recruit_ranks', {}).get(f'{guild}/{owner}/{key}') for state in states
                 if isinstance(state, dict)]
        valid = [r for r in ranks if describe(r, key, now)]
        if valid:
            newest = max(valid, key=lambda r: r['at'])
            lines.append(f"{label}　{describe(newest, key, now)}")
    return lines
