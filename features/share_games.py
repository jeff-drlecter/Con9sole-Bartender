"""Resolve public game shortcuts to private, member-specific Discord responses."""

import asyncio

import discord

from core.squad_modes import DOUBLE_UP
from features import game_id_options
from features.central_layout import GAME_CHATS
from features.channel_locator import channel_links
from features.community_directory import DirectoryError, DirectoryUnavailable
from features.language_preferences import language
from features.plan_browse_ui import words

_ROUTES = {slug: (cid, label) for cid, (_, slug, label) in GAME_CHATS.items()}
_LINKS = {
    ('fc', 'guides'): 'FC27 攻略',
    ('tft', 'updates'): 'TFT 官方更新',
    ('tft', 'guides'): 'TFT 攻略',
}
_NONE = discord.AllowedMentions.none()


def _provider(game):
    recommendation = game_id_options.GAMES.get(_ROUTES[game][1])
    if recommendation and recommendation.default != game_id_options.TEMP:
        return recommendation.default
    return None


def game_actions(game: str) -> tuple[tuple[str, str], ...]:
    if game not in _ROUTES:
        return ()
    if game == 'fc':
        actions = [('clubs', '公會目錄'), ('find', '搵隊友'), ('voice', '開房指引')]
    elif game == 'tft':
        actions = [('find', '雙人搭檔'), ('live', '即時看板'), ('updates', '官方更新')]
    else:
        actions = [('find', '搵隊友'), ('live', '即時看板'), ('voice', '開房指引')]
    actions.append(('notify', '組隊通知'))
    if provider := _provider(game):
        label = {'riot': 'Riot ID', 'ea': 'EA ID'}.get(provider)
        actions.append(('id', '登記 ' + (label or game_id_options.FIELDS[provider].label)))
    if (game, 'guides') in _LINKS:
        actions.append(('guides', '攻略情報'))
    return tuple(actions)


async def _private(i, text, **kwargs):
    send = i.followup.send if i.response.is_done() else i.response.send_message
    await send(text, ephemeral=True, allowed_mentions=_NONE, **kwargs)


async def _unavailable(i):
    await _private(i, words(i, '暫時無法開啟。請確認可查看該遊戲專區，再從分享卡重試。',
                            '暫時開唔到。請確認睇到呢個遊戲專區，再由分享卡試多次。'))


async def _board(i, cog, game, *, live):
    """Use the same checked cards as the chat prompt, without publishing a draft."""
    from features import plan_services, squad_recommend, squad_tonight_cards
    from features.share_access import viewer
    from features.squad_chat_prompt import Request, configured_game

    cid, label = _ROUTES[game]
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        async with asyncio.timeout(20):
            checked = await squad_tonight_cards.query_cards(cog, i.guild, i.user.id, cid, label)
            snapshot = await squad_recommend.checked_rooms(cog, i, label, cid) if live else None
            member, channel = await plan_services.fresh_source(i.guild, i.user.id, cid)
            if (member.id != i.user.id or member.pending or channel.id != cid
                    or configured_game(cog, channel) != label or not viewer(i, game)
                    or not i.client.is_ready() or i.client.get_cog('SquadPlans') is not cog):
                raise plan_services.AccessError('denied')
            rooms = squad_recommend.visible_rooms(cog, snapshot, member)
            plans, interests = squad_tonight_cards.current_cards(cog, checked, i.guild_id, cid, label)
    except (plan_services.AccessError, discord.HTTPException, discord.RateLimited, OSError, ValueError):
        return await _unavailable(i)
    request = Request('interest', mode=DOUBLE_UP) if game == 'tft' and not live else None
    embed = squad_tonight_cards.cards_embed(i, plans, interests, request=request, rooms=rooms)
    if live:
        embed.title = f'{label} · 即時看板'
    await _private(i, words(i, f'到 <#{cid}> 查看原卡或使用 `/約局` 找隊友。',
                            f'去 <#{cid}> 睇原卡或者用 `/約局` 搵隊友。'), embed=embed)


async def open_game(i, game: str, action: str):
    """The public dispatcher has checked viewer(i, game). Never edit its message."""
    if action not in dict(game_actions(game)):
        return await _unavailable(i)
    if action == 'clubs':
        cog = i.client.get_cog('CommunityDirectory')
        if not cog:
            return await _unavailable(i)
        try:
            await cog.render_directory(i, shared_fc=True)
        except (DirectoryError, DirectoryUnavailable) as error:
            await cog.cog_app_command_error(i, error)
        return
    if action == 'notify':
        cog = i.client.get_cog('SquadCards')
        if cog:
            return await cog.menu_entry(i)
    elif action == 'id':
        from features.game_id_ui import open_provider
        return await open_provider(i, _provider(game))
    elif action in ('find', 'live'):
        cog = i.client.get_cog('SquadPlans')
        if cog:
            return await _board(i, cog, game, live=action == 'live')
    elif action == 'voice':
        cid, label = _ROUTES[game]
        return await _private(i, words(i,
            f'到「開個 Call」選擇 {label}，或在 <#{cid}> 使用 `/開房`。回原房請從「進行中」加入，再按開房會另開新房。',
            f'去「開個 Call」揀 {label}，或者喺 <#{cid}> 用 `/開房`。返原房請喺「進行中」揀返間房，再撳開房會另開新房。'))
    elif (game, action) in _LINKS:
        link = channel_links(i, _LINKS[game, action], language(i.user))
        if link:
            return await _private(i, link)
    await _unavailable(i)
