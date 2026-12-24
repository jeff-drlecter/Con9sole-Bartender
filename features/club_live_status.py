"""Private, read-only presentation of checked room and recruitment facts."""
from typing import NamedTuple

from core import squad_modes
from features.plan_browse_ui import clipped, words
from features.squad_card_fc import joinable
from features.squad_plans import PLAY_STYLES, confirmed

PRIORITY = {'open': 0, 'ask': 1, 'closed': 2, 'full': 3}


class RoomStatus(NamedTuple):
    availability: str
    humans: int
    occupied: int
    limit: int
    missing: int | None
    linked: bool


def room_status(voice, session, game, plan):
    # Discord counts bots towards its voice limit. Recruitment is independent.
    occupants = voice.members
    humans = sum(not m.bot for m in occupants)
    limit = voice.user_limit
    if plan:
        capacity = plan.get('capacity')
        missing = max(0, capacity - plan['party'] - len(confirmed(plan))) if capacity is not None else None
    else:
        missing = session.get('missing')
    valid_count = missing is None or type(missing) is int and 0 <= missing <= 99
    if not valid_count:
        missing = None
    if (limit and len(occupants) >= limit) or missing == 0:
        availability = 'full'
    elif not plan and session.get('fc_drop_in') is False:
        availability = 'closed'
    elif (not plan and valid_count and game == squad_modes.GAME_LABELS['fc']
          and session.get('fc_drop_in') is True and joinable(voice, session)):
        availability = 'open'
    else:
        availability = 'ask'
    return RoomStatus(availability, humans, len(occupants), limit, missing, bool(plan))


def room_field(i, item, *, number=None):
    """Return a private field for an already authorized current_rooms result."""
    state = item['availability']
    room_full = item['limit'] and item['occupied'] >= item['limit']
    if state == 'open':
        label = words(i, '可中途加入', '可以中途加入')
    elif state == 'full':
        label = '語音房已滿' if room_full else '招募已滿'
    elif state == 'closed':
        label = words(i, '暫不接受中途加入', '暫時唔接受中途加入')
    else:
        label = words(i, '請先向房主確認', '請先問房主')
    game = clipped(' '.join(item['game'].split()), 64)
    mode = clipped(' '.join(item['mode'].split()), 80)
    style = PLAY_STYLES.get(item.get('play_style'))
    info = ' · '.join(filter(None, (mode, style)))
    people = words(i, f"語音房內 {item['humans']} 位玩家", f"語音房入面有 {item['humans']} 位玩家")
    if item['limit']:
        people += f"（上限 {item['limit']} 人）"
    missing = item['missing']
    if missing is not None:
        if item['linked']:
            places = words(i, f'約局尚有 {missing} 個名額', f'約局仲有 {missing} 個位')
        else:
            places = words(i, f'招募尚缺 {missing} 人', f'招募仲欠 {missing} 人')
        if not missing:
            places = '招募已滿'
        if places != label:
            people += ' · ' + places
    action = words(i, '查看原卡', '睇原卡')
    link = f"[{action}]({item['url']})"
    prefix = f'{number} · ' if number is not None else ''
    return f'🎧 {prefix}語音房進行中 · {game} · {label}', '\n'.join(filter(None, (info, people, link)))
