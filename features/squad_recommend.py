"""Rank only authorized public cards. No chat text or player history is stored."""
import re

from features.plan_services import AccessError


async def checked_rooms(cog, i, game, channel):
    from features.squad_chat_prompt import GAME_CHATS
    if channel not in GAME_CHATS:
        return None
    from features.club_live import ALL_GAMES, check_rooms
    cards = cog.bot.get_cog('SquadCards')
    if not cards or not cog.bot.is_ready():
        raise AccessError('unavailable')
    before = openings(cog, cards, channel, game)
    if not cards.state.get('sessions'):
        return channel, game, before, None
    checked = await check_rooms(cog, i, cards, False, ALL_GAMES, channel_id=channel, game=game)
    return channel, game, before, (cards, checked)


def openings(cog, cards, channel, game):
    # In particular catch a drop-in room created during the final REST check.
    from features.club_live import room
    result = set()
    for key, session in cards.state.get('sessions', {}).items():
        if session.get('destination') != channel:
            continue
        snapshot = room(cog, cog.bot.get_channel(int(key)), session, False)
        if snapshot and snapshot.game == game and snapshot.status.availability == 'open':
            result.add((key, snapshot))
    return result


def visible_rooms(cog, live, member):
    if live is None:
        return []
    from features.club_live import current_rooms
    channel, game, before, checked = live
    cards = cog.bot.get_cog('SquadCards')
    if not cards or not cog.bot.is_ready() or openings(cog, cards, channel, game) != before:
        raise AccessError('source_changed')
    if not checked:
        return []
    rooms = current_rooms(cog, *checked, False, member)
    # Filtering a stale, inaccessible or unverified source does not prove
    # the absence of a drop-in team. Fail privately instead of posting again.
    if rooms is None or (before and not any(r['availability'] == 'open' for r in rooms)):
        raise AccessError('source_changed')
    return rooms


def same_mode(row, mode):
    # Accept a preset with platform or other fields. Never infer a match
    # from partial words like "REC" in another title or from a chat quote.
    value = (row.get('mode') or '').casefold()
    return bool(re.search(r'(?:^|[／/·｜|，,])\s*' + re.escape(mode.casefold()) + r'\s*(?:$|[／/·｜|，,])', value))


def recommended(rows, request):
    if not request or not request.mode:
        return rows

    def priority(row):
        text = (row.get('mode') or '') + (row.get('focus') or '')
        return (row.get('availability') in ('closed', 'full'),
                not same_mode(row, request.mode),
                request.beginner and row.get('play_style') != 'beginner',
                bool(request.detail and request.detail not in text),
                row.get('start', 0))

    return sorted(rows, key=priority)
