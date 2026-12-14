"""Voluntary tonight interest -> private time preview -> edit the same formal card."""
from __future__ import annotations

import asyncio
from copy import copy
from types import SimpleNamespace

import discord

from core.ui import SafeView
from core.card_navigation import MainMenuButton
from features.community_outcomes import test_channel
from features.plan_services import AccessError, fresh_source
from features.squad_interest_card_state import valid_interest_mode

NONE = discord.AllowedMentions.none()
FAILURES = (AccessError, discord.HTTPException, discord.RateLimited, OSError, asyncio.TimeoutError, ValueError)


def url(row):
    return f"https://discord.com/channels/{row['guild']}/{row['channel']}/{row['message']}"


def interest_card(row):
    safe = discord.utils.escape_mentions(discord.utils.escape_markdown(row['game']))
    expired = row['status'] == 'expired'
    embed = discord.Embed(title=f"🌙 {safe} · {'意向已截止' if expired else '今晚先揪人'}", colour=0x4087DE)
    embed.description = ('本晚意向已結束。想另約時間，可開啟新的約局。' if expired else
        f"有興趣 {1 + len(row['members'])} 人（包括發起人）\n時間待定 · 有其他人表態後，由原發起人設定時間。\n"
        '有興趣不等於報名；正式約局後請自行按卡報名。')
    if row.get('mode'):
        mode = discord.utils.escape_mentions(discord.utils.escape_markdown(row['mode']))
        if row.get('focus'):
            mode += ' · ' + row['focus']
        if row.get('needed'):
            mode += f" · 尚缺 {row['needed']} 人"
        embed.add_field(name='玩法', value=mode, inline=False)
    embed.set_footer(text='不公開興趣名單 · 不會開啟語音房或發送提醒')
    embed.add_field(name='截止時間', value=f"<t:{row['expires']}:f>（香港／台灣時間 04:00）", inline=False)
    return embed


async def destination(cog, i, channel_id, *, welcome=False, gather=False, board=False):
    from cogs.squad_plans import allowed
    from features.squad_chat_prompt import configured_game
    # Fetch the bot first on the board path: check the player's roles and the
    # game's current route after this network round trip, not before it.
    if gather:
        bot_member = copy(await i.guild.fetch_member(cog.bot.user.id))
    if board:
        import config
        from features.menu_actions import is_private_component
        if (not gather or welcome or not is_private_component(i) or i.channel_id != config.WELCOME_CHANNEL_ID
                or channel_id in (i.channel_id, config.SQUAD_TEST_CHANNEL_ID) or not cog.bot.is_ready()):
            raise AccessError('wrong_source')
        origin, _ = await fresh_source(i.guild, i.user.id, i.channel_id)
        member, channel = await fresh_source(i.guild, i.user.id, channel_id)
        if getattr(origin, "pending", True) or test_channel(channel) or channel.id != channel_id or not cog.bot.get_cog("SquadCards"):
            raise AccessError('denied')
    elif welcome:
        from features.welcome_fc_pilot import authorize
        member, channel, _ = await authorize(cog, i, channel_id)
    else:
        if i.guild is None or i.channel_id != channel_id:
            raise AccessError('wrong_source')
        member, channel = await fresh_source(i.guild, i.user.id, channel_id)
    if gather and getattr(member, 'pending', True):
        raise AccessError('pending')
    if not allowed(SimpleNamespace(guild_id=i.guild_id, user=member, channel=channel)):
        raise AccessError('denied')
    game = configured_game(cog, channel)
    if not game:
        raise AccessError('route_changed')
    if not gather:
        bot_member = copy(await i.guild.fetch_member(cog.bot.user.id))
    if welcome:
        member, channel, game = await authorize(cog, i, channel_id)
    bot_member.guild = channel.guild
    perms = channel.permissions_for(bot_member)
    if not all(getattr(perms, field, False) for field in
               ('view_channel', 'send_messages', 'embed_links', 'read_message_history')):
        raise AccessError('bot_denied')
    return member, channel, game


async def authorize(cog, i, key, *, owner=False, public=False):
    row = cog.book.interest(key)
    if (not row or row['guild'] != i.guild_id or row['channel'] != i.channel_id
            or owner and row['owner'] != i.user.id
            or public and getattr(i.message, 'id', None) != row['message']):
        raise AccessError('wrong_source')
    member, channel, game = await destination(cog, i, row['channel'])
    if game != row['game'] or not row.get('message'):
        raise AccessError('source_changed')
    message = await channel.fetch_message(row['message'])
    if message.author.id != cog.bot.user.id:
        raise AccessError('wrong_author')
    return row, member, channel, message


async def reply(i, content, **kwargs):
    kwargs.setdefault('embed', None)
    await i.edit_original_response(content=content, allowed_mentions=NONE, **kwargs)


async def open_interest(cog, i, channel, *, prompt_id, expires, welcome=False,
                        expected_game=None, board_target=None, mode=None, focus=None, needed=None):
    """Called after the prompt owner/route check and ephemeral defer."""
    from features.plan_browse_ui import words

    def text(neutral, hk):
        return words(i, neutral, hk)

    try:
        if type(prompt_id) is not int or prompt_id <= 0:
            raise ValueError('原提示無法核對，未發出意向卡。')
        async with cog.lock:
            gather = expected_game is not None
            board = board_target is not None
            _, channel, game = await destination(cog, i, board_target if board else channel.id,
                                                  welcome=welcome, gather=gather, board=board)
            if expected_game is not None and game != expected_game:
                raise AccessError('route_changed')
            if not valid_interest_mode(game, mode):
                await reply(i, text('請重新選擇本遊戲的玩法。未發布意向卡。',
                                    '請重新揀呢隻遊戲嘅玩法。未出意向卡。'), view=None)
                return
            from features.welcome_fc_pilot import pilot_active
            if welcome:
                from features.welcome_fc_pilot import (authorize as welcome_authorize, current_interests,
                    current_plans, query_interests, query_plans)
                from features.squad_card_fc import current_rooms, query_rooms, room_sources
                cards = i.client.get_cog('SquadCards')
                checked_plans = await query_plans(cog, i, channel)
                checked = await query_interests(cog, i, channel)
                initial_rooms = room_sources(cards, channel.id)
                checked_rooms = await query_rooms(cards, i, channel)
                _, channel, _ = await welcome_authorize(cog, i, channel.id)
                if cog.book.clock() >= expires:
                    await reply(i, text('提示已到期；請重新開啟約局。', '提示已到期；請重新開約局。'), view=None)
                    return
                plans = current_plans(cog, checked_plans, i.guild_id, channel.id, i.user.id)
                existing = current_interests(cog, checked, i.guild_id, channel.id)
                if room_sources(cards, channel.id) - initial_rooms:
                    raise AccessError('source_changed')
                rooms = current_rooms(cards, checked_rooms, channel.id)
                if rooms:
                    await reply(i, text(f"已有可中途加入的球會房：[查看原卡]({rooms[0]['url']})。未建立新卡。",
                        f"已有可以中途加入嘅球會房：[睇原卡]({rooms[0]['url']})。未開新卡。"), view=None)
                    return
                if plans:
                    await reply(i, text(f"已有今晚可加入的 FC 約局：[查看原卡]({plans[0]['url']})。未建立新卡。",
                        f"已有今晚仲有位嘅 FC 約局：[睇原卡]({plans[0]['url']})。未開新卡。"), view=None)
                    return
                if existing:
                    await reply(i, text(f"已有仍在揪人的 FC 意向卡：[查看原卡]({url(existing[0])})。未建立新卡。",
                        f"已有仲揪緊人嘅 FC 意向卡：[睇原卡]({url(existing[0])})。未開新卡。"), view=None)
                    return
            else:
                from features.squad_tonight_cards import cards_embed, current_cards, query_cards
                checked = await query_cards(cog, i.guild, i.user.id, channel.id, game)
                from features.squad_recommend import checked_rooms, visible_rooms
                live = await checked_rooms(cog, i, game, channel.id) if gather else None
                if board and live is None:
                    from features.squad_card_fc import room_sources, query_rooms, current_rooms
                    cards = cog.bot.get_cog('SquadCards')
                    if not cards:
                        raise AccessError('unavailable')
                    initial = room_sources(cards, channel.id)
                    verified_rooms = await query_rooms(cards, i, channel)
                member, channel, current_game = await destination(cog, i, channel.id, gather=gather, board=board)
                if current_game != game:
                    raise AccessError('route_changed')
                if cog.book.clock() >= expires:
                    await reply(i, text('提示已到期；請重新開啟約局。', '提示已到期；請重新開約局。'), view=None)
                    return
                if board and live is None:
                    if cards is not cog.bot.get_cog('SquadCards') or room_sources(cards, channel.id) - initial:
                        raise AccessError('source_changed')
                    rooms = current_rooms(cards, verified_rooms, channel.id)
                    if rooms:
                        await reply(i, text(f"已有可加入的球會房。[查看原卡]({rooms[0]['url']})",
                                            f"已有可以加入嘅球會房。[睇原卡]({rooms[0]['url']})"), view=None)
                        return
                active_rooms = visible_rooms(cog, live, member)
                plans, existing = current_cards(cog, checked, i.guild_id, channel.id, game)
                if plans or existing or any(r['availability'] == 'open' for r in active_rooms):
                    await reply(i, text('請先查看已有原卡；未建立新卡，亦未新增興趣或報名。',
                        '請先睇已有嘅原卡；未開新卡，亦未新增興趣或報名。'),
                        embed=cards_embed(i, plans, existing, rooms=active_rooms), view=None)
                    return
            if cog.book.clock() >= expires or welcome and not pilot_active():
                await reply(i, text('提示已到期；請重新開啟約局。', '提示已到期；請重新開約局。'), view=None)
                return
            row, created = cog.book.begin_interest(guild=i.guild_id, channel=channel.id,
                owner=i.user.id, prompt=prompt_id, game=game, mode=mode, analytics_test=test_channel(channel),
                focus=focus, needed=needed)
            if created:
                message = await channel.send(embed=interest_card(row), view=InterestView(cog, row),
                    allowed_mentions=NONE, silent=True)
                cog.book.publish_interest(row['id'], message.id)
                row = cog.book.interest(row['id'])
            if expected_game is not None and not created:
                await reply(i, text('今晚已有處理紀錄。未另發新卡或新增興趣，請查看原頻道。',
                                    '今晚已有處理紀錄。冇再出卡或登記興趣，請睇原頻道。'), view=None)
                return
            if expected_game is not None and (row['status'] != 'open' or cog.book.clock() >= row['expires']):
                await reply(i, text('已發布的意向卡已截止，請重新查看今晚約局。',
                                    '已發出嘅意向卡已截止，請重新睇今晚約局。'), view=None)
                return
        content = (text(f"[查看原卡]({url(row)}) · 已計入發起人（有興趣）；尚未確認時間或報名。其他人可自行表態；有人表態後可設定時間。未開啟提醒或遊戲訂閱。",
                        f"[睇原卡]({url(row)}) · 已計入發起人（有興趣）；未確認時間或報名。其他人可以自己表態；有人表態後可以設定時間。未開提醒或遊戲訂閱。") if row.get('message') else
                   text('這個提示已有發送紀錄，但未能核實結果；不會重發，請查看原頻道。',
                        '呢個提示已有發送紀錄，但未核實到結果；唔會重發，請睇原頻道。'))
        await reply(i, content, view=None)
    except FAILURES:
        await reply(i, text('未能核對已有原卡、權限或發送結果；未確認報名。意向卡狀態請以原頻道為準，不會另發或重發。',
            '未核對到已有原卡、權限或發送結果；未確認報名。意向卡狀態請以原頻道為準，唔會另發或重發。'), view=None)


async def refresh_interest(cog, row):
    """Only edits a known message. Call under cog.lock, including recovery."""
    from cogs.squad_plans import PlanView, card
    from features.squad_chat_prompt import configured_game
    if not row.get('message') or row['status'] == 'converted':
        return False
    was_conversion = row['status'] == 'converting'
    try:
        channel = await cog.bot.fetch_channel(row['channel'])
        if channel.guild.id != row['guild'] or configured_game(cog, channel) != row['game']:
            raise AccessError('route_changed')
        if row['status'] == 'converting':
            # A restart must not complete a conversion after its owner lost access.
            probe = SimpleNamespace(guild=channel.guild, guild_id=row['guild'],
                channel_id=row['channel'], user=SimpleNamespace(id=row['owner']))
            _, channel, _ = await destination(cog, probe, row['channel'])
        message = await channel.fetch_message(row['message'])
        if message.author.id != cog.bot.user.id:
            raise AccessError('wrong_author')
        cog.book.expire_interests()
        row = cog.book.interest(row['id'])
        if row['status'] == 'converting':
            # Editing the known message is retry-safe even after a lost response.
            plan = row['pending']
            await message.edit(content=None, embed=card(plan, channel.guild),
                               view=PlanView(cog, plan), allowed_mentions=NONE)
            cog.book.finish_interest_plan(row['id'])
        else:
            await message.edit(content=None, embed=interest_card(row), view=InterestView(cog, row), allowed_mentions=NONE)
            cog.book.clean_interest(row['id'], row['revision'])
        return not was_conversion or row['status'] == 'converting'
    except (discord.NotFound, discord.Forbidden, AccessError):
        cog.book.clean_interest(row['id'], row['revision'], unavailable='source_unavailable')
        return False
    except (discord.HTTPException, discord.RateLimited, OSError, asyncio.TimeoutError, ValueError):
        # Keep durable work for the normal tick; never send a replacement.
        return False


class InterestView(SafeView):
    def __init__(self, cog, row):
        super().__init__(timeout=None)
        self.cog, self.key = cog, row['id']
        for action, label in (('join', '我有興趣'), ('leave', '撤回興趣'), ('time', '發起人設定時間')):
            button = discord.ui.Button(label=label, custom_id=f"interest:{self.key}:{action}",
                disabled=row['status'] not in {'open', 'posting'})
            async def callback(i, action=action):
                await self.handle(i, action)
            button.callback = callback
            self.add_item(button)
        self.add_item(MainMenuButton(row=1))

    async def handle(self, i, action):
        from features.plan_browse_ui import words
        row = self.cog.book.interest(self.key)
        # Modal opening is read-only. Do no REST here, preserving Discord's response deadline;
        # submit and confirmation re-authorize everything using fresh source permissions.
        if action == 'time':
            if (not row or row['owner'] != i.user.id or row['guild'] != i.guild_id
                    or row['channel'] != i.channel_id or row['message'] != getattr(i.message, 'id', None)
                    or row['status'] != 'open' or self.cog.book.clock() >= row['expires'] or not row['members']):
                await i.response.send_message('只有原發起人可在有人表態後設定時間；請查看原卡。', ephemeral=True)
                return
            from features.squad_interest_card_form import InterestForm
            await i.response.send_modal(InterestForm(self.cog, i.channel, row))
            return
        await i.response.defer(ephemeral=True, thinking=True)
        saved = False
        try:
            async with self.cog.lock:
                await authorize(self.cog, i, self.key, public=True)
                row = self.cog.book.respond_interest(self.key, i.user.id, join=action == 'join')
                saved = True
                refreshed = await refresh_interest(self.cog, row)
            content = (words(i, '已記錄「有興趣」，尚未確認報名。正式約局後請到原卡自行報名。',
                '已記錄「有興趣」，未確認報名。轉成正式約局後請去原卡自己報名。') if action == 'join' else
                words(i, '已撤回興趣；未變更任何正式約局報名。', '已撤回興趣；冇改任何正式約局報名。'))
            content += words(i, f' [查看原卡]({url(row)}) · 未開啟提醒或遊戲訂閱。',
                f' [睇原卡]({url(row)}) · 未開提醒或遊戲訂閱。')
            if not refreshed:
                content += words(i, ' 原卡顯示暫未確認更新，稍後會重試更新同一張卡。',
                    ' 暫時未確認到原卡顯示已更新，稍後會重試更新同一張卡。')
            await reply(i, content)
        except FAILURES as exc:
            if saved:
                await reply(i, words(i, '選擇已保存，但未能確認畫面更新。請查看原卡；未確認報名或開啟通知。',
                    '選擇已儲存，但未確認到畫面更新。請睇原卡；未確認報名或開通知。'))
            else:
                await reply(i, str(exc) if isinstance(exc, ValueError) else words(i,
                    '無法核對原卡或權限，未更改興趣。', '核對唔到原卡或權限，未更改興趣。'))
