"""Optional directory details. Original keys are the only foreign keys, even after renumbering."""
from __future__ import annotations

from copy import deepcopy
import json
import re

from core.json_storage import atomic_write_json
from features.community_game import canonical_game
from features.community_numbers import FC, PREFIXES, fc_sequence, next_number

# Existing guide inventory in config.GAME_GUIDE_FORUM_IDS. Editions are labels
# for members, never inputs to squad/voice routing or guesses from this year's date.
EDITIONS = {
    'EA SPORTS FC': ('FC 27', 'FC 26', 'FC 25'),
    'NBA 2K': ('NBA 2K27', 'NBA 2K26'),
}
JOBS = {'deputy': '副會長', 'recruit': '招募聯絡', 'review': '遊戲內審批聯絡'}
EMPTY = {'revision': 0, 'alias': None, 'edition': None, 'jobs': {}}


def game_label(card, info):
    edition = info['edition']
    if edition == 'FC 27' and canonical_game(card['game']) == FC:
        return 'EA SPORTS FC・FC 27'
    return f"{canonical_game(card['game'])} · {edition}" if edition else card['game']


def valid_number(key, game):
    prefix = PREFIXES.get(canonical_game(game))
    return bool(prefix and isinstance(key, str) and re.fullmatch(
        re.escape(prefix) + r'-(?!000)[0-9]{3}', key))


def proposed_number(card, cards, details):
    key = card['key']
    sequence = fc_sequence(cards, details)
    if key in sequence or details.get(key, EMPTY)['alias'] or valid_number(key, card['game']):
        return None
    reserved = set(cards) | set(sequence.values()) | {info['alias'] for info in details.values()}
    return next_number(card['game'], reserved)


def _validate(details, cards):
    if not isinstance(details, dict) or not details.keys() <= cards.keys():
        raise ValueError
    reserved = set(cards)
    for key, info in details.items():
        if not isinstance(info, dict) or info.keys() != EMPTY.keys():
            raise ValueError
        if type(info['revision']) is not int or info['revision'] < 1:
            raise ValueError
        card = cards[key]
        alias = info['alias']
        if alias is not None:
            if not valid_number(alias, card['game']) or alias in reserved:
                raise ValueError
            reserved.add(alias)
        choices = EDITIONS.get(canonical_game(card['game']), ())
        if info['edition'] is not None and info['edition'] not in choices:
            raise ValueError
        jobs = info['jobs']
        if not isinstance(jobs, dict) or not jobs.keys() <= JOBS.keys():
            raise ValueError
        for seat in jobs.values():
            if (not isinstance(seat, dict) or set(seat) != {'uid', 'accepted'}
                    or type(seat['uid']) is not int or not 0 < seat['uid'] < 2**64
                    or type(seat['accepted']) is not bool):
                raise ValueError


class Details:
    def __init__(self, directory):
        self.directory = directory
        self.path = directory.path.with_suffix('.details.json')

    def read(self, cards=None):
        from features.community_directory import DirectoryUnavailable, unique_object
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise DirectoryUnavailable from exc
        if cards is None:
            cards = self.directory._load()['cards']
        try:
            if len(raw) > 1_000_000:
                raise ValueError
            data = json.loads(raw, object_pairs_hook=unique_object)
            if (not isinstance(data, dict) or set(data) != {'version', 'guild_id', 'details'}
                    or type(data['version']) is not int or data['version'] != 1
                    or type(data['guild_id']) is not int or data['guild_id'] != self.directory.guild_id):
                raise ValueError
            _validate(data['details'], cards)
            return data['details']
        except (ValueError, KeyError, TypeError, RecursionError) as exc:
            raise DirectoryUnavailable from exc

    def change(self, card, expected, **changes):
        from features.community_directory import DirectoryError, DirectoryUnavailable
        cards = self.directory._load()['cards']
        key = card['key']
        details = self.read(cards)
        current = details.get(key, EMPTY)
        if cards.get(key) != card or current != expected:
            raise DirectoryError('公會卡剛有變動，請重新開啟。')
        if 'alias' in changes and (current['alias'] or not changes['alias']
                                   or proposed_number(card, cards, details) != changes['alias']):
            raise DirectoryError('新代碼已變動，請重新預覽。')
        details[key] = dict(deepcopy(current), **changes, revision=current['revision'] + 1)
        try:
            _validate(details, cards)
            if current['jobs'].get('review', {}).get('accepted'):
                # Authorization must never revive if an older directory is restored.
                from features.community_applications import invalidate
                invalidate(self.directory.guild_id, key)
            atomic_write_json(self.path, dict(version=1, guild_id=self.directory.guild_id, details=details))
        except (OSError, ValueError, TypeError) as exc:
            raise DirectoryUnavailable from exc
