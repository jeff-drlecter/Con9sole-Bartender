"""Translate a confirmed Discord position to the original SquadCards route."""
from features.central_layout import layout_for
from features.squad_game_chat import GAME_CHATS, approved_chat, central_chat, reserved_channel


def route_table(settings):
    routes = dict(settings.get('routes', {}))
    if 'category' in settings:
        key = str(settings['category'])
        if routes.setdefault(key, settings.get('destination')) != settings.get('destination'):
            routes[key] = None
    return routes


def central_destination(source, routes):
    game = central_chat(source)
    if (not game or routes.get(str(game.route_id)) != game.chat_id
            or not approved_chat(source, routes, GAME_CHATS[game.chat_id][2])):
        return None
    return game


def voice_destination(room, routes):
    """Never treat a shared category, an untracked room or a hub as a game."""
    from features.lounge_voice import for_channel
    if for_channel(room):
        return None
    layout = layout_for(getattr(room, 'guild', None))
    category = getattr(room, 'category_id', None)
    if layout and layout.reserved(room):
        if category != layout.active_category_id or str(category) in routes:
            return None
        from features.central_voice import room_game
        game = room_game(room)
        if not game:
            return None
        source = room.guild.get_channel(game.chat_id)
        if central_destination(source, routes) != game:
            return None
        return game.chat_id
    destination = routes.get(str(category))
    if layout and destination:
        from features.central_voice import requires_binding
        if requires_binding(room):
            return None
        # Do not let old rooms publish across a partial cutover.
        for game in layout.games:
            if game.chat_id == destination:
                source = room.guild.get_channel(destination)
                if (getattr(source, 'category_id', None) != game.route_id
                        or category != game.route_id):
                    return None
    return destination


def paired_voice(source, voice, *, hub=False):
    from features.lounge_voice import for_channel
    lounge = for_channel(source) or for_channel(voice)
    if lounge:
        if source.guild.id != voice.guild.id:
            return False
        if hub:
            return lounge.public_pair(source, voice)
        return lounge.chat_matches(source) and lounge.room_matches(voice)
    if not (reserved_channel(source) or reserved_channel(voice)):
        from features.central_voice import requires_binding
        return (source.category_id == voice.category_id and not requires_binding(voice)
                and not requires_binding(source))
    game = central_chat(source)
    if not game or voice.guild.id != source.guild.id:
        return False
    if hub:
        from features.central_voice import hub_game
        return hub_game(voice) == game
    from features.central_voice import room_game
    return room_game(voice) == game
