"""Private last look before opening a live voice room. Never connect a member."""
import asyncio

import discord
from features.plan_browse_ui import words

NONE = discord.AllowedMentions.none()


def add_checks(view, i, rooms):
    """Bind each button to its snapshot and return the displayed positions with buttons."""
    numbered = set()
    for idx, item in enumerate((rooms or [])[:3], 1):
        if item['availability'] not in ('ask', 'open'):
            continue
        source = item.get('source')
        if source is None:
            continue
        label = words(i, '核對房況', '睇房況')
        button = discord.ui.Button(label=f'{label} · {idx}', emoji='🎧', row=2)

        async def check(click, source=source):
            if await view.interaction_check(click):
                await recheck(view, click, *source)

        button.callback = check
        view.add_item(button)
        numbered.add(idx)
    return numbered


async def recheck(view, i, room_key, original):
    from features import club_live as live

    await i.response.defer(ephemeral=True, thinking=True)
    result = None
    try:
        async with asyncio.timeout(live.BOARD_TIMEOUT):
            await view.entry(i)
            cog = view.cog
            cards = cog.bot.get_cog('SquadCards')
            if cards is None or not live.unique_room_card(cards, room_key, original):
                raise live.plans.AccessError('source_changed')
            checked = await live.check_rooms(cog, i, cards, view.beginner, live.ALL_GAMES,
                                              channel_id=original.destination, game=original.game)
            matching = [row for row in checked if row[0] == room_key and row[1] == original]
            member, _ = await view.entry(i)
            current = live.current_rooms(cog, cards, matching, view.beginner, member, for_board=True)
            if current and current[0].get('source') == (room_key, original) and not view.is_finished():
                result = current[0]
    except live.FAILURES:
        pass

    if not result:
        text = words(i, '房況或權限可能已改變，請重新整理看板。',
                     '房況或者權限可能變咗，請重新整理看板。')
    elif result['availability'] == 'open':
        text = words(i, '剛核對房間仍有空位。名額不會保留，請自行選擇是否加入。',
                     '啱啱核對過仲有位，唔會留位。你可以自己決定入唔入。')
        text += f"\n[🎧 加入語音](https://discord.com/channels/{i.guild_id}/{int(room_key)})"
    else:
        text = words(i, '房主尚未開放直接加入。請在原卡先詢問房主。',
                     '房主未開放直接加入，請去原卡問一問房主。')
        text += f"\n[查看原卡]({result['url']})"

    await i.followup.send(text, ephemeral=True, allowed_mentions=NONE, suppress_embeds=True)
