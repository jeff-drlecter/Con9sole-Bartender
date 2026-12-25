"""Exact per-guild bindings. Category IDs constrain placement, never select a game."""
import json
from dataclasses import dataclass

import config
from core.squad_modes import TFT, game_from_title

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


GAME_CHATS = {**GATHER_ROUTES, **SPORTS}
GAME_PARENTS = frozenset(parent for parent, _, _ in GAME_CHATS.values())




def chat_binding(channel, parent_id, bindings):
    """Match the original chat ID within its approved lane. Never infer from order."""
    if getattr(channel, 'category_id', None) != parent_id:
        return None
    return bindings.get(channel.id)


@dataclass(frozen=True)
class Game:
    chat_id: int
    hub_id: int
    role_id: int
    label: str
    route_id: int  # stable settings key, independent of current Discord position
    legacy_title: str = ""  # exact pre-move category title for subscription keys


@dataclass(frozen=True)
class Layout:
    chat_category_id: int
    hub_category_id: int
    active_category_id: int
    games: tuple[Game, ...]

    def __post_init__(self):
        ids = [self.chat_category_id, self.hub_category_id, self.active_category_id]
        if not self.games or not isinstance(self.games, tuple):
            raise ValueError("empty or mutable game bindings")
        for game in self.games:
            ids.extend((game.chat_id, game.hub_id, game.role_id, game.route_id))
            if not game.label.strip() or len(game.label) > 65:
                raise ValueError("invalid game label")
        if (any(type(i) is not int or i <= 0 for i in ids)
                or len(ids) != len(set(ids)) or config.TEMPLATE_CATEGORY_ID in ids):
            raise ValueError("invalid or ambiguous game bindings")

    def chat(self, channel):
        return chat_binding(channel, self.chat_category_id, {g.chat_id: g for g in self.games})

    def reserved(self, channel):
        from utils import TEMP_VC_CHATS
        return getattr(channel, 'id', None) in TEMP_VC_CHATS or getattr(channel, 'category_id', None) in (
            self.chat_category_id, self.hub_category_id, self.active_category_id)


def production_layout(raw: str) -> Layout | None:
    """Explicit non-secret deployment setting. No discovery or fallback on bad input."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        if (not isinstance(data, list) or len(data) != 5 or data[0] != config.GUILD_ID
                or type(data[0]) is not int or not isinstance(data[4], list)):
            raise ValueError
        _, chat, hubs, active, entries = data
        games = []
        forbidden = {config.GUILD_ID, config.SQUAD_TEST_CHANNEL_ID, *GAME_PARENTS, *GAME_CHATS,
                     *config.GAME_GUIDE_FORUM_IDS, config.VERIFIED_ROLE_ID, config.MOD_ROLE_ID,
                     *config.ADMIN_ROLE_IDS, *config.HELPER_ROLE_IDS}
        for entry in entries:
            if not isinstance(entry, list) or len(entry) != 4:
                raise ValueError
            cid, hub, role, title = entry
            route, _, label = GAME_CHATS[cid]
            if any(i in forbidden for i in (chat, hubs, active, hub, role)):
                raise ValueError
            if (not isinstance(title, str) or not title.strip() or len(title) > 100
                    or game_from_title(title) not in ({label, "NBA 2K27"} if label == "NBA 2K" else {label})
                    or any(g.legacy_title.casefold() == title.casefold() for g in games)):
                raise ValueError
            games.append(Game(cid, hub, role, label, route, title))
        return Layout(chat, hubs, active, tuple(games))
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError("Invalid CENTRAL_GAME_LAYOUT. Check reviewed game bindings.") from exc


PRODUCTION = production_layout(config.CENTRAL_GAME_LAYOUT)


def layout_for(guild):
    if getattr(guild, 'id', None) != config.GUILD_ID:
        return None
    return PRODUCTION
