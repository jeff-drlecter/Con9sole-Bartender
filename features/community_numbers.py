"""Stable public codes. Previewing old cards never changes a key or creates an alias."""
from features.community_game import canonical_game

PREFIXES = {
    'EA SPORTS FC': 'ea-sports-fc', 'NBA 2K': 'nba-2k', 'Where Winds Meet': 'where-winds-meet',
    'Monster Hunter': 'monster-hunter', 'GTA': 'gta', 'GTA VI': 'gta-vi',
    '聯盟戰棋 TFT': 'tft', 'Helldivers 2': 'helldivers-2', 'Battlefield 6': 'battlefield-6',
    'Delta Force': 'delta-force', 'Apex Legends': 'apex-legends',
    'The First Descendant': 'the-first-descendant',
}


def next_number(game, reserved):
    prefix = PREFIXES.get(canonical_game(game))
    if not prefix:
        return None
    # The entire directory, including archived and legacy cards, is capped at 500.
    return next((code for n in range(1, 1000) if (code := f'{prefix}-{n:03}') not in reserved), None)


def preview_numbers(cards):
    """Admin/offline planning only. None requires manual game reconciliation."""
    reserved = set(cards)
    result = {}
    for key, card in sorted(cards.items()):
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
