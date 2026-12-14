"""On-demand, owner-only comparison. Never render activity text or change access."""
import asyncio
import unicodedata

import discord

import config
from core.permissions import is_verified_member
from features.club_live_preferences import GAME_ACCESS
from features.language_preferences import language
from features.plan_services import AccessError
from features.squad_chat_prompt import GAME_CHATS


# Exact game titles only. In particular, a shared launcher or League of Legends
# does not identify a TFT player. No details, custom statuses or substring hits.
TITLES = {
    'hd2': ('Helldivers 2', '絕地戰兵 2'),
    'tfd': ('The First Descendant', '第一繼承者'),
    'mh': ('Monster Hunter Wilds', '魔物獵人 荒野', '魔物獵人 荒野 Wilds',
           'Monster Hunter Rise', 'Monster Hunter: World'),
    'gta': ('Grand Theft Auto V', 'Grand Theft Auto V Enhanced', 'Grand Theft Auto V Legacy',
            'Grand Theft Auto Online', 'GTA Online', 'Grand Theft Auto VI'),
    'apex': ('Apex Legends', 'Apex 英雄'),
    'wwm': ('Where Winds Meet', '燕雲十六聲'),
    'bf': ('Battlefield 6', 'Battlefield REDSEC', '戰地風雲 6'),
    'df': ('Delta Force', '三角洲行動'),
    'tft': ('Teamfight Tactics', '聯盟戰棋', 'Teamfight Tactics: League of Legends Strategy Game'),
    'fc': tuple(f'EA SPORTS FC{gap}{year}' for year in range(24, 28) for gap in (' ', '')),
    '2k': tuple(f'NBA 2K{year}' for year in range(25, 28)),
}


def normalized(name):
    name = name.replace('™', '').replace('®', '')
    return ' '.join(unicodedata.normalize('NFKC', name).casefold().split())


ROUTES = {normalized(title): (GAME_ACCESS[channel], label)
          for channel, (_, slug, label) in GAME_CHATS.items() if channel in GAME_ACCESS
          for title in TITLES.get(slug, ())}


def result(member, playing):
    locale = language(member)
    hk = locale == 'hk'
    selected = {role.id for role in member.roles}
    matches = set()
    if playing.status in (discord.Status.online, discord.Status.idle, discord.Status.dnd):
        for activity in playing.activities:
            if activity.type != discord.ActivityType.playing or not isinstance(activity.name, str):
                continue
            match = ROUTES.get(normalized(activity.name))
            if match:
                matches.add(match)
    if not matches:
        return ('未能認出你而家玩緊嘅遊戲。可以直接去 <id:customize> 揀分區。' if hk else
                '目前沒有可辨識的遊戲活動。可以直接到 <id:customize> 選擇遊戲專區。')
    available = {role.id for role in member.guild.roles if not role.managed}
    missing = sorted(label for role, label in matches if role in available and role not in selected)
    if missing:
        games = '、'.join(missing)
        if hk:
            return (f'🎮 **{games}**\n你仲未揀對應嘅遊戲身份。去 <id:customize> 揀返，'
                    '再返嚟重新整理睇約局。今次冇幫你報名或開通知。')
        group = '遊戲身分組' if locale == 'tw' else '遊戲專區'
        return (f'🎮 **{games}**\n你尚未選擇對應的{group}。請到 <id:customize> 選擇，'
                '再回到看板重新整理查看約局。這次沒有報名或開啟通知。')
    if all(role in selected for role, _ in matches):
        return ('你已經揀晒認到嘅遊戲，返看板睇吓有冇局啦。' if hk else
                '已選擇所有辨識到的遊戲，可以回到看板查看約局。')
    return ('暫時核對唔到遊戲身份，請去 <id:customize> 睇吓。' if hk else
            '暫時無法確認遊戲身分組，請到 <id:customize> 查看。')


def verified(member, owner):
    return (member.id == owner and not member.bot and not member.pending
            and is_verified_member(member))


async def compare_game(board, i):
    # A new ephemeral response, never a replacement of Welcome or the board.
    await i.response.defer(ephemeral=True, thinking=True)
    try:
        async with asyncio.timeout(10):
            owner = board.source.owner
            if not config.GAME_DISCOVERY_ENABLED or not i.client.intents.presences:
                raise AccessError('disabled')
            member, _ = await board.entry(i)
            if not verified(member, owner):
                raise AccessError('denied')
            # REST member objects have no presence. Avoid stale/offline results
            # and never fall back to scanning the guild or stored activities.
            players = await i.guild.query_members(user_ids=[owner], limit=5, presences=True, cache=False)
            if len(players) != 1 or not verified(players[0], owner):
                raise AccessError('unavailable')
            member, _ = await board.entry(i)
            if not verified(member, owner) or board.is_finished():
                raise AccessError('denied')
            content = result(member, players[0])
    except (AccessError, discord.DiscordException, OSError, RuntimeError, ValueError):
        content = ('暫時核對唔到，請確認已完成驗證，稍後再開看板。' if language(i.user) == 'hk' else
                   '暫時無法核對，請確認已完成驗證，稍後重新開啟看板。')
    await i.edit_original_response(content=content, allowed_mentions=discord.AllowedMentions.none())
