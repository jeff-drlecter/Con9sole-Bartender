"""Read-only bridge from a verified stream category to existing club cards."""
import asyncio

import discord

import config
from features import plan_services as plans
from features.community_outcomes import test_channel
from features.game_discovery import TITLES, normalized
from features.plan_browse_ui import clipped, words
from features.squad_chat_prompt import GAME_CHATS, configured_game
from features.squad_plans import ACTIVE, confirmed, deadline

# Twitch categories, never arbitrary stream titles, chat, or partial matches.
DESTINATIONS = {normalized(title): (cid, game)
                for cid, (_, slug, game) in GAME_CHATS.items()
                for title in (*TITLES.get(slug, ()), game)}


def available(p, gid, cid, game, now):
    if (not p or p['guild'] != gid or p['channel'] != cid or p['game'] != game
            or not p.get('message') or p['status'] not in ACTIVE or 'capacity' not in p
            or any(p.get(flag) for flag in ('test', 'is_test', 'analytics_test', 'unavailable'))):
        return False
    if p['status'] != 'live' and now > deadline(p):
        return False
    return p['capacity'] is None or p['party'] + len(confirmed(p)) < p['capacity']


async def listing(i, cid, game):
    cog = i.client.get_cog('SquadPlans')
    if (not cog or not i.client.is_ready() or i.guild_id != config.GUILD_ID
            or i.guild.id != i.guild_id or cid == config.SQUAD_TEST_CHANNEL_ID):
        raise plans.AccessError('unavailable')
    now = cog.book.clock()
    candidates = sorted((p for p in cog.book.all() if available(p, i.guild_id, cid, game, now)),
                        key=lambda p: (p['status'] != 'live', p['start'], p['id']))
    checked = []
    for p in candidates[:5]:
        try:
            await plans.source(cog, i.guild, i.user.id, p)
        except plans.AccessError as exc:
            if exc.reason in ('card_deleted', 'source_mismatch'):
                continue
            raise
        checked.append(p)
        if len(checked) == 3:
            break
    member, channel = await plans.fresh_source(i.guild, i.user.id, cid)
    if (member.id != i.user.id or member.pending or channel.id != cid or test_channel(channel)
            or not channel.permissions_for(member).send_messages or configured_game(cog, channel) != game
            or not i.client.is_ready() or i.client.get_cog('SquadPlans') is not cog):
        raise plans.AccessError('denied')
    lines = [f'🎮 **{game}**']
    for p in checked:
        if cog.book.get(p['id']) != p or not available(p, i.guild_id, cid, game, cog.book.clock()):
            continue
        when = '進行中' if p['status'] == 'live' else f"<t:{int(p['start'])}:f>"
        mode = clipped(' '.join(p['mode'].split()), 52) or '自由組隊'
        link = f"https://discord.com/channels/{i.guild_id}/{cid}/{p['message']}"
        lines.append(f'{when} · {mode} · [查看約局]({link})')
    if len(lines) == 1:
        lines.append(words(i, '目前沒有找到可加入的約局。', '暫時搵唔到可以加入嘅局。'))
    lines.append(words(i, f'前往 <#{cid}> 查看更多。瀏覽不會報名或通知其他人。',
                       f'去 <#{cid}> 睇更多。淨係睇唔會報名或通知人。'))
    return '\n'.join(lines)


async def show_game_plans(i, game_name):
    """Caller has already deferred a new ephemeral response, never edit the live card."""
    route = DESTINATIONS.get(normalized(game_name))
    if not route:
        text = words(i, '無法對應遊戲分區，請從「我的俱樂部」查看即時看板。',
                     '未配對到遊戲分區，請去「我的俱樂部」睇即時看板。')
    else:
        try:
            async with asyncio.timeout(12):
                text = await listing(i, *route)
        except (plans.AccessError, discord.DiscordException, OSError):
            text = words(i, '暫時無法查看約局，請確認已選擇遊戲分區後再試。',
                         '暫時睇唔到約局，請確認已揀遊戲分區再試。')
    await i.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
                          suppress_embeds=True)
