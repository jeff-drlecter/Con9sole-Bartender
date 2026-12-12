"""Short-lived Helldivers codes. Called only on the bot event loop after Ticket.resolve."""
import asyncio
import re
import time
import uuid

from features.game_ids import TTL


class Codes:
    def __init__(self):
        self.deadline = time.monotonic() + TTL
        self.codes = {}
        self.revision = uuid.uuid4().hex
        self.accepted = set()


def _remove(cache, scope, revision):
    if scope in cache and cache[scope].revision == revision:
        del cache[scope]


def exchange(ticket, partner, *, submit=None, consent=False, expected=None, withdraw=False):
    """Bound to both players' voice epochs, the original room/card and the bot boot."""
    scope = ticket.scope(partner)
    actor = ticket.source.owner
    cache = getattr(ticket.cog, '_session_friend_codes', None)
    if cache is None:
        cache = ticket.cog._session_friend_codes = {}
    pair = cache.get(scope)
    if pair and time.monotonic() >= pair.deadline:
        del cache[scope]
        pair = None
    if withdraw:
        if not pair or expected != pair.revision or actor not in pair.codes:
            return {'state': 'changed'}
        del cache[scope]
        pair = None
    if submit is not None:
        if not re.fullmatch(r'#?[0-9]{4}[- ]?[0-9]{4}', submit):
            raise ValueError('請填遊戲社交頁產生的好友碼，例如 1234-5678。')
        if pair is None:
            pair = cache[scope] = Codes()
            asyncio.get_running_loop().call_later(TTL, _remove, cache, scope, pair.revision)
        if actor in pair.codes:
            raise ValueError('已填寫好友碼。如要重填，請先撤回本次交換。')
        pair.codes[actor] = submit
    if not pair or actor not in pair.codes:
        return {'state': 'missing', 'own_missing': True}
    if partner not in pair.codes:
        return {'state': 'missing', 'own_missing': False, 'own': pair.codes[actor],
                'revisions': pair.revision}
    if consent:
        if expected != pair.revision:
            return {'state': 'changed'}
        pair.accepted.add(actor)
    result = {'state': 'waiting' if actor in pair.accepted else 'ready',
              'revisions': pair.revision, 'own': pair.codes[actor]}
    if {actor, partner} <= pair.accepted:
        result.update(state='shared', partner=pair.codes[partner])
    return result
