"""Read-only, source-checked cards for this game's current local evening."""
import discord

from features.plan_browse_ui import clipped, words
from features.plan_services import AccessError
from features.squad_recommend import recommended, same_mode
from features.squad_plans import PLAY_STYLES, confirmed, deadline, public_status, tonight_end


def link(row):
    return f"https://discord.com/channels/{row['guild']}/{row['channel']}/{row['message']}"


def relevant(row, guild, channel, game):
    return (row and row['guild'] == guild and row['channel'] == channel
            and row['game'] == game)


def active_interest(row, now):
    return (row['status'] in {'posting', 'open', 'converting'}
            and now < row['expires'] == tonight_end(now))


def active_plan(row, now):
    return (row['status'] in {'posting', 'open', 'due', 'gathering'}
            and tonight_end(now) - 86400 <= row['start'] < tonight_end(now)
            and now <= deadline(row))


async def query_cards(cog, guild, actor, channel, game):
    """Any relevant unavailable/uncertain card blocks creation, never means empty."""
    from features.plan_services import source
    checked = []
    for kind, rows, active in (('plan', cog.book.all(), active_plan),
                              ('interest', cog.book.interests(), active_interest)):
        for row in rows:
            if not relevant(row, guild.id, channel, game) or not active(row, cog.book.clock()):
                continue
            if row['status'] in {'posting', 'converting'} or row.get('unavailable'):
                raise AccessError('unknown_result')
            await source(cog, guild, actor, row)
            checked.append((kind, row['id'], row['message']))
    return checked


def current_cards(cog, checked, guild, channel, game):
    """Re-read after all awaits; replacement cards require their own source check."""
    known = set(checked)
    for kind, rows, active in (('plan', cog.book.all(), active_plan),
                              ('interest', cog.book.interests(), active_interest)):
        for row in rows:
            if (relevant(row, guild, channel, game) and active(row, cog.book.clock())
                    and (kind, row['id'], row.get('message')) not in known):
                raise AccessError('source_changed')
    plans, interests = [], []
    for kind, key, message in checked:
        row = cog.book.get(key) if kind == 'plan' else cog.book.interest(key)
        if not relevant(row, guild, channel, game):
            raise AccessError('source_changed')
        if row.get('message') != message or row.get('unavailable'):
            raise AccessError('source_changed')
        active = active_plan if kind == 'plan' else active_interest
        if not active(row, cog.book.clock()):
            continue
        if row['status'] in {'posting', 'converting'}:
            raise AccessError('unknown_result')
        if kind == 'interest':
            interests.append(row)
        else:
            remaining = None if row['capacity'] is None else max(0, row['capacity'] - row['party'] - len(confirmed(row)))
            if remaining is None or remaining > 0:
                plans.append(dict(public_status(row), url=link(row), remaining=remaining))
    return plans, interests


def cards_embed(i, plans, interests, *, request=None, rooms=()):
    from features.club_live_status import room_field
    mode = getattr(request, 'mode', None)
    plans, interests, rooms = (recommended(rows, request) for rows in (plans, interests, rooms))

    def title(row):
        game = clipped(row['game'], 64)
        if not mode:
            return game
        return (words(i, '相同玩法', '同玩法') if same_mode(row, mode)
                else words(i, '其他或未指定玩法', '其他或未揀玩法')) + ' · ' + game

    embed = discord.Embed(title=words(i, '本遊戲今晚約局與意向卡', '呢隻遊戲今晚嘅約局同意向卡'), colour=0x4087DE)
    for room in rooms[:3]:
        name, value = room_field(i, room)
        embed.add_field(name=name, value=value, inline=False)
    for row in plans[:10]:
        spaces = '招募人數不限' if row['remaining'] is None else f"尚有 {row['remaining']} 個名額"
        style = PLAY_STYLES.get(row.get('play_style'), '')
        embed.add_field(name=title(row) + (' · ' + style if style else ''), inline=False,
            value=f"<t:{int(row['start'])}:f> · {spaces}\n{clipped(row['mode'], 100)}\n[查看原約局卡]({row['url']})")
    for row in interests[:10]:
        topic = ' · '.join(filter(None, (row.get('mode'), row.get('focus'))))
        embed.add_field(name=title(row) + (' · ' + clipped(topic, 80) if topic else '') + ' · 時間待定', inline=False,
            value=f"有興趣 {1 + len(row['members'])} 人（包括發起人）\n"
                  f"<t:{row['expires']}:f> 截止 · 有興趣不等於確認報名\n[查看原意向卡]({link(row)})")
    embed.description = words(i,
        f'找到 {len(plans)} 個仍有名額的約局、{len(interests)} 張意向卡，各顯示前 10 項。請到原卡自行選擇；本次查看未新增興趣或報名。',
        f'搵到 {len(plans)} 個仲有位嘅局、{len(interests)} 張意向卡，各顯示頭 10 項。請去原卡自己揀；今次查看未新增興趣或報名。')
    if not plans and not interests and not rooms:
        embed.description = words(i,
            '目前沒有核對到本遊戲今晚仍有名額的約局或意向卡。可選擇先揪人，或在已有時間時開啟私人約局草稿。未新增興趣或報名。',
            '暫時未搵到呢隻遊戲今晚仲有位嘅局或意向卡。可以先揪人，或者有時間時開私人約局草稿。未新增興趣或報名。')
    if rooms:
        embed.description = words(i, f'正在遊玩 · {len(rooms)} 個語音房。', f'玩緊 · {len(rooms)} 個語音房。') + embed.description
    if mode:
        lead = words(i, '優先顯示相同玩法', '同玩法排先')
        if request.beginner:
            lead += words(i, '及新手友善的隊伍', '同新手友善嘅隊伍')
        embed.description = f'🔎 **{request.label}** · {lead}\n' + embed.description
    # Discord caps all embed text at 6,000 characters per message.
    while len(embed) > 5900 and embed.fields:
        embed.remove_field(len(embed.fields) - 1)
    embed.set_footer(text=words(i, '香港／台灣時間 04:00 截止 · 未開啟提醒或遊戲訂閱',
        '香港／台灣時間 04:00 截止 · 未開提醒或遊戲訂閱'))
    return embed
