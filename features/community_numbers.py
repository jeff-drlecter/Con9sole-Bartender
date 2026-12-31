"""Stable public codes. Previewing old cards never changes a key or creates an alias."""
from features.community_game import canonical_game

PREFIXES = {
    'EA SPORTS FC': 'ea-sports-fc', 'NBA 2K': 'nba-2k', 'Where Winds Meet': 'where-winds-meet',
    'Monster Hunter': 'monster-hunter', 'GTA': 'gta', 'GTA VI': 'gta-vi',
    '聯盟戰棋 TFT': 'tft', 'Helldivers 2': 'helldivers-2', 'Battlefield 6': 'battlefield-6',
    'Delta Force': 'delta-force', 'Apex Legends': 'apex-legends',
    'The First Descendant': 'the-first-descendant',
}


FC = 'EA SPORTS FC'
FIRST_FC = 'ea-sports-fc-001'
# Original references (including the fourth club's original code) stay immutable.
FC_SEQUENCE = {key: f'ea-sports-fc-{n:03}'
               for n, key in enumerate(('1', '2', '3', FIRST_FC), 1)}


def fc_sequence(cards, details):
    """All or nothing. Never derive a number from names or the current list order."""
    if not all(k in cards and canonical_game(cards[k]['game']) == FC for k in FC_SEQUENCE):
        return {}
    aliases = {k: info['alias'] for k, info in details.items() if info['alias']}
    # Do not reassign an unrelated (even archived) key or an existing alias.
    if (set(cards).difference(FC_SEQUENCE).intersection(FC_SEQUENCE.values())
            or aliases.keys() & FC_SEQUENCE.keys()
            or set(aliases.values()).intersection(FC_SEQUENCE.values())):
        from features.community_directory import DirectoryError
        raise DirectoryError('FC 公會代碼有衝突，請管理員核對原有代碼。')
    return FC_SEQUENCE.copy()


def next_number(game, reserved):
    prefix = PREFIXES.get(canonical_game(game))
    if not prefix:
        return None
    # The entire directory, including archived and legacy cards, is capped at 500.
    return next((code for n in range(1, 1000) if (code := f'{prefix}-{n:03}') not in reserved), None)


def preview_numbers(cards):
    """Admin/offline planning only. None requires manual game reconciliation."""
    sequence = fc_sequence(cards, {})
    reserved = set(cards) | set(sequence.values())
    result = dict(sequence)
    for key, card in sorted(cards.items()):
        if key in sequence:
            continue
        prefix = PREFIXES.get(canonical_game(card['game']))
        if not prefix:
            result[key] = None
            continue
        suffix = key.removeprefix(prefix + '-')
        if len(suffix) == 3 and key != suffix and suffix.isascii() and suffix.isdigit() and int(suffix):
            result[key] = key
        else:
            result[key] = next_number(card['game'], reserved)
            reserved.add(result[key])
    return result
