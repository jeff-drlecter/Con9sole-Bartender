"""A rank belongs only to the original, still-present room host."""
import sqlite3

import discord
from core import squad_modes
from features import tempvc_storage
from features.recruit_rank import ROUTES, describe, ladder, remember
from features.recruit_rank_ui import RankForm, NONE

FIELD = '🏅 發起人排位（自報）'


def game(channel, session):
    return squad_modes.category_voice_game(channel, session) or session.get('game')


def capture(channel, session):
    if game(channel, session) not in ROUTES:
        return
    try:
        owner = tempvc_storage.creator_id(channel.id)
    except (sqlite3.Error, OSError):
        return
    if owner and any(m.id == owner and not m.bot for m in channel.members):
        session['rank_host'] = owner


def add_field(embed, channel, session):
    label = describe(session.get('recruit_rank'), ladder(game(channel, session), session.get('mode')))
    if label:
        embed.add_field(name=FIELD, value=label, inline=False)


def add_button(view, actor):
    cog, room, session = view.cog, view.key, view.session
    if (not actor or actor.id != session.get('rank_host') or not session.get('message')
            or session.get('plan_id') or session.get('voice_invite', {}).get('plan')):
        return
    button = discord.ui.Button(label='我的排位（選填）', emoji='🏅', row=3)

    async def choose(i):
        channel = cog.bot.get_channel(int(room))
        key = ladder(game(channel, session), session.get('mode'))
        if not key:
            return await i.response.send_message('請先選擇積分、雙人搭檔、烽火地帶或全面戰場。', ephemeral=True)
        previous = session.get('recruit_rank')
        if (i.user.id != actor.id or view.is_finished() or channel is None
                or i.user not in channel.members or session.get('ended') is not None
                or cog.state['sessions'].get(room) is not session):
            return await i.response.send_message('請由原房主在房內重新開啟設定。', ephemeral=True)

        async def submit(click, rank):
            await click.response.defer(ephemeral=True, thinking=True)
            async with cog.lock:
                result = await update(view, click, key, previous, rank)
            await click.followup.send(result, ephemeral=True, allowed_mentions=NONE)

        await i.response.send_modal(RankForm(i.user, key, submit, voice=True))
    button.callback = choose
    view.add_item(button)


async def update(view, i, key, previous, rank):
    cog, room, session = view.cog, view.key, view.session
    stale = '原卡、房主或玩法已改變，請在原招募卡重新開啟設定。'
    if view.is_finished() or rank is None or not describe(rank, key):
        return stale
    context = await cog.community_room(i, room, session, view.community_source, for_rank=True)
    if not context:
        return stale
    _, channel, host = context
    if host != i.user.id or host != session.get('rank_host') or not session.get('message'):
        return stale
    # Edit just the existing embed. No render/post fallback, notification dispatch or content edit.
    try:
        destination = cog.bot.get_channel(session['destination'])
        if not destination:
            return stale
        msg = await destination.fetch_message(session['message'])
        if (msg.author.id != cog.bot.user.id or msg.id != session['message'] or len(msg.embeds) != 1
                or host != tempvc_storage.creator_id(channel.id)
                or not any(m.id == host for m in channel.members)
                or session.get('recruit_rank') is not previous or view.is_finished()
                or ladder(game(channel, session), session.get('mode')) != key):
            return stale
        embed = msg.embeds[0].copy()
        for index in reversed(range(len(embed.fields))):
            if embed.fields[index].name == FIELD:
                embed.remove_field(index)
        add_field(embed, channel, dict(session, recruit_rank=rank))
        await msg.edit(embed=embed, allowed_mentions=NONE)
    except (discord.HTTPException, OSError, sqlite3.Error):
        return '未能確認原卡更新，會員卡未變更。請先查看原卡。'
    old = cog.state.get('recruit_ranks', {})
    cog.state['recruit_ranks'] = dict(old)
    session['recruit_rank'] = rank
    remember(cog.state, i.guild_id, host, rank)
    try:
        cog.save()
    except OSError:
        cog.state['recruit_ranks'] = old
        session['recruit_rank'] = previous
        return '招募卡已更新，但未能保存排位，請稍後重新設定。'
    return '已更新原招募卡及你的私人會員卡。'
