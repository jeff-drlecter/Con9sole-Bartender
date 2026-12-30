"""Voluntary FC Clubs choices. Private choices only. Never persist panel tickets or expose choices on cards."""
from collections import Counter
from dataclasses import dataclass, field

import config
from core.squad_modes import GAME_LABELS, MODE_PRESETS
from features.squad_plans import confirmed, deadline

FC = config.FC_WELCOME_PILOT_CHANNEL_ID
POSITIONS = {
    'GK': '龍門', 'CB': '中堅', 'LB': '左閘', 'RB': '右閘',
    'CDM': '防守中場', 'CM': '中場', 'CAM': '進攻中場', 'LM': '左中場', 'RM': '右中場',
    'LW': '左翼', 'RW': '右翼', 'ST': '前鋒', 'flex': '可補位',
}
WITHDRAW = 'withdraw'
LIMIT = 2048
TTL = 2 * 3600


def eligible(plan, uid, now):
    return (plan and plan['guild'] == config.GUILD_ID and plan['channel'] == FC
            and plan.get('message') and plan.get('game') == GAME_LABELS['fc']
            and plan.get('mode') == MODE_PRESETS['fc'][0]
            and plan['status'] in {'open', 'due', 'gathering'} and not plan.get('session')
            and now <= deadline(plan) and (uid == plan['owner'] or uid in confirmed(plan)))


def occurrence(plan):
    return (plan['guild'], plan['channel'], plan['message'], plan['owner'], plan['game'],
            plan['mode'], plan['start'], plan.get('assembly', {}).get('generation'))


@dataclass(frozen=True)
class Selection:
    occurrence: tuple
    choice: str | None
    expires: float
    ticket: object = field(default_factory=object)


class PositionsFull(Exception):
    """Keep the roster available without evicting another player's choice."""


class Positions:
    """Each latest private page holds a single-use identity, even after withdrawal."""

    def __init__(self):
        self.entries = {}
        self.unavailable = False

    def retained(self, plans, now, entries=None):
        # Called under PlanBook.lock on every committed transition, including
        # leave then rejoin between clicks. Never try to infer that from a final list.
        participants = {}
        kept = {}
        for key, entry in (self.entries if entries is None else entries).items():
            plan = plans.get(key[0])
            if key[0] not in participants:
                participants[key[0]] = ({plan['owner'], *confirmed(plan)}
                                        if plan and eligible(plan, plan['owner'], now) else set())
            if (now >= entry.expires or key[1] not in participants[key[0]]
                    or occurrence(plan) != entry.occurrence):
                continue
            kept[key] = entry
        return kept

    def apply(self, book, checked, uid, *, page=None, value=None):
        """Finish a fresh source check atomically. None on stale page or plan."""
        with book.lock:
            now = book.clock()
            plans = book.state['plans']
            from features.plan_position_store import available
            if not available(book) or type(checked.get('revision')) is not int:
                if page is None:
                    raise PositionsFull
                return None
            self.entries = self.retained(plans, now)
            plan = plans.get(checked['id'])
            if (not eligible(plan, uid, now) or type(plan.get('revision')) is not int
                    or occurrence(plan) != occurrence(checked)
                    or plan.get('revision') != checked.get('revision')):
                return None
            key = (plan['id'], uid)
            prior = self.entries.get(key)
            if page is None:
                if prior is None and len(self.entries) >= LIMIT:
                    raise PositionsFull
                if value is not None:
                    return None
            elif prior is None or prior.ticket is not page:
                return None
            if value is not None and value not in POSITIONS and value != WITHDRAW:
                return None
            choice = prior.choice if prior else None
            expires = prior.expires if prior else now + TTL
            if value is not None:
                choice = None if value == WITHDRAW else value
                expires = now + TTL
            current = Selection(occurrence(plan), choice, expires)
            if value is not None and (choice is not None or prior.choice is not None):
                # Commit the receipt before acknowledging, never rotate the live
                # ticket or change the visible distribution on a failed write.
                try:
                    book._write(book.state, selections={**self.entries, key: current})
                except OSError:
                    return None
                if self.entries.get(key) is not current:
                    return None
            else:
                self.entries[key] = current
            return current.ticket, self.summary(plan, choice)

    def summary(self, plan, choice):
        on_time, later = Counter(), Counter()
        late = set(plan.get('late', ()))
        for uid in {plan['owner'], *confirmed(plan)}:
            entry = self.entries.get((plan['id'], uid))
            group = later if uid in late and uid != plan['owner'] else on_time
            group[entry.choice if entry else None] += 1

        def label(value):
            return '可補位' if value == 'flex' else value or '未選'

        def counts(group):
            return '、'.join(f'{label(pos)} × {group[pos]}' for pos in (*POSITIONS, None)
                             if group[pos]) or '無'

        lines = [f'⚽ **今場踢咩位？** (Beta)　你：{label(choice)}',
                 f'準時意向　{counts(on_time)}', f'稍後到　{counts(later)}']
        if plan['party'] > 1:
            lines.append(f"原班另 {plan['party'] - 1} 人位置未知。")
        lines.extend(['只向發起人及已確認隊友顯示總數。小隊仍可能推斷個人選擇。',
                      '自願、不鎖位。選位即同意暫存最多兩小時，重啟後保留。可改選或撤回，離隊或開局即清除。'])
        return '\n'.join(lines)
