"""Exact game families for optional squad links, never for access or routing."""
import unicodedata

from core.squad_modes import GAME_LABELS, PLAN_MODES
from features.squad_game_chat import TITLES


def _key(label):
    return " ".join(unicodedata.normalize("NFKC", label).casefold().split())


def _families():
    # Existing plan labels and multilingual chat names, not chat intent patterns.
    extra = {
        "EA SPORTS FC": ("FC 27", "FC27", "EA FC 27", "EA SPORTS FC 27", "EA SPORTS FC27"),
        "Monster Hunter": ("Monster Hunter Wilds", "魔物獵人 荒野", "MH Wilds"),
        "GTA": ("GTA Online",),
        "GTA VI": ("GTA 6", "GTA6", "Grand Theft Auto VI", "Grand Theft Auto 6", "俠盜獵車手6"),
    }
    aliases = {}
    for label in (*PLAN_MODES, "GTA VI"):
        family = "NBA 2K" if label == "NBA 2K27" else label
        profiles = [key for key, game in GAME_LABELS.items() if game == label]
        for name in (label, *profiles, *TITLES.get(label, ()), *extra.get(label, ())):
            key = _key(name)
            if aliases.setdefault(key, family) != family:
                aliases[key] = None
    return aliases


_GAMES = _families()


def canonical_game(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 100:
        return None
    return _GAMES.get(_key(value))


def same_game(left: object, right: object) -> bool:
    game = canonical_game(left)
    return game is not None and game == canonical_game(right)
