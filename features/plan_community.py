"""Optional community on a squad plan. The directory remains the source of public names."""
import logging
import sqlite3
from copy import copy
from types import SimpleNamespace

import discord

from core.permissions import is_admin_or_helper
from features.community_directory import DirectoryUnavailable
from features.member_names import plain_name
from features.plan_services import AccessError, fresh_source, source
from features.squad_community import choose_community, matching_community
from features.squad_plans import ACTIVE
from features.tempvc_settings import community_room_name

log = logging.getLogger(__name__)


def draft_line(cog, data):
    key = data.get('community_key')
    if not key:
        return ''
    card = matching_community(cog.bot, key, data.get('game'))
    if card is None:
        return '\n本局公會已無法查閱，請重新選擇或移除。'
    preview = community_room_name(card['name'], data.get('mode', ''))
    return f"\n🏷️ 本局公會：{plain_name(card['name'])} · 預計房名：{plain_name(preview)}"


def add_draft_picker(view, data, owner_id):
    button = discord.ui.Button(label='選擇公會（選填）', row=1)

    async def open_picker(interaction):
        if not await view.interaction_check(interaction):
            return
        game = data.get('game')

        def current():
            return not view.used and not view.is_finished() and data.get('game') == game

        # Defer the update to the private draft so the selection can refresh that same message.
        await interaction.response.defer()

        async def select(click, key):
            from cogs.squad_plans import allowed
            try:
                member, channel = await fresh_source(click.guild, click.user.id, view.channel.id)
            except AccessError:
                await click.edit_original_response(content='無法核對原頻道，請重新開啟草稿。')
                return
            if (click.user.id != owner_id or not current()
                    or not allowed(SimpleNamespace(guild_id=click.guild_id, user=member), channel)):
                await click.edit_original_response(content='草稿已關閉或無法修改。')
                return
            if key and not matching_community(view.cog.bot, key, game):
                await click.edit_original_response(content='此公會已無法選擇。')
                return
            if key:
                data['community_key'] = key
            else:
                data.pop('community_key', None)
            await interaction.edit_original_response(content=view.summary(), view=view,
                                                     allowed_mentions=discord.AllowedMentions.none())
            await click.edit_original_response(content='已更新草稿的公會選擇。')

        await choose_community(interaction, view.cog.bot, select, game=game, is_current=current,
                               current_key=data.get('community_key'))

    button.callback = open_picker
    view.add_item(button)


async def community_context(cog, interaction, initial):
    """Fresh original-card access; staff assistance is limited to an owned live room."""
    from cogs.squad_plans import allowed
    from features import tempvc_storage
    from utils import is_temp_vc_id
    if (not initial or initial['status'] not in ACTIVE
            or initial['guild'] != interaction.guild_id or initial['channel'] != interaction.channel_id):
        raise AccessError('denied')
    member, channel = await source(cog, interaction.guild, interaction.user.id, initial, community_staff=True)
    staff = False
    if (member.id != initial['owner'] and is_admin_or_helper(member)
            and initial.get('voice') and initial['status'] in {'gathering', 'live'}):
        try:
            room = copy(await interaction.guild.fetch_channel(initial['voice']))
        except (discord.HTTPException, OSError) as exc:
            raise AccessError('room_unavailable') from exc
        if not isinstance(room, discord.VoiceChannel) or room.guild.id != initial['guild']:
            raise AccessError('room_unavailable')
        room.guild = member.guild  # Use the same freshly fetched role permissions.
        staff = (isinstance(room, discord.VoiceChannel) and room.guild.id == initial['guild']
                 and is_temp_vc_id(room.id) and tempvc_storage.creator_id(room.id) == initial['owner']
                 and room.permissions_for(member).view_channel and room.permissions_for(member).connect)
    current = cog.book.get(initial['id'])
    if (not current or current['status'] not in ACTIVE
            or staff and current['status'] not in {'gathering', 'live'}
            or any(current.get(k) != initial.get(k)
            for k in ('owner', 'message', 'channel', 'voice', 'game', 'community_key'))
            or not (staff or (member.id == initial['owner']
                and allowed(SimpleNamespace(guild_id=interaction.guild_id, user=member), channel)))):
        raise AccessError('denied')
    return member, staff


async def edit_plan_community(cog, interaction, plan_id):
    initial = cog.book.get(plan_id)
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        await community_context(cog, interaction, initial)
    except AccessError:
        await interaction.followup.send('只限發起人，或協助已開局語音房的 Admin／Helper；請確認原卡及房間權限。', ephemeral=True)
        return

    async def select(click, key):
        async with cog.lock:
            try:
                member, staff = await community_context(cog, click, initial)
                if key and not matching_community(cog.bot, key, initial['game']):
                    raise ValueError('公會已無法選擇，請重新開啟。')
                updated = cog.book.set_community(plan_id, member.id, key, expected=initial, community_staff=staff)
                synced = await sync_community_rooms(cog, updated)
                refresh = cog.refresh_card if updated.get('voice') else cog.refresh
                refreshed = await refresh(cog.book.get(plan_id))
            except AccessError:
                await click.edit_original_response(content='無法核對原卡或你的權限。')
                return
            except ValueError as exc:
                await click.edit_original_response(content=str(exc))
                return
        message = '已儲存本局公會設定。'
        if not synced or not refreshed:
            message += '卡片或房名仍待同步。'
        elif updated.get('room_alias'):
            message += '已保留自訂房名。'
        elif updated.get('voice'):
            message += '語音房名稱會按 Discord 改名限制更新。'
        await click.edit_original_response(content=message)

    def current():
        plan = cog.book.get(plan_id)
        return (plan and plan['status'] in ACTIVE and plan['game'] == initial['game']
                and plan.get('community_key') == initial.get('community_key'))

    await choose_community(interaction, cog.bot, select, game=initial['game'], is_current=current,
                           current_key=initial.get('community_key'))


async def sync_community_rooms(cog, plan):
    """Hand off persisted room IDs to TempVC. Clear a receipt only after durable acceptance."""
    complete = True
    for room_id in plan.get('community_rooms_pending', []):
        room = cog.bot.get_channel(room_id)
        try:
            if room is None:
                room = await cog.bot.fetch_channel(room_id)
            plan = cog.book.get(plan['id'])
            if room_id not in plan.get('community_rooms_pending', []):
                continue
            if not isinstance(room, discord.VoiceChannel) or room.guild.id != plan['guild']:
                # IDs cannot change channel type or move to another guild.
                cog.book.community_room_synced(plan['id'], room_id, plan)
                continue
            tempvc = cog.bot.get_cog('TempVC')
            if tempvc is None:
                return False
            name, mode = None, ''
            if plan.get('voice') == room_id and plan['status'] in {'gathering', 'live'}:
                name = plan.get('room_alias')
                if not name:
                    community = matching_community(cog.bot, plan.get('community_key'), plan['game'], strict=True)
                    if community:
                        name, mode = community['name'], plan['mode']
            if not await tempvc.set_community_name(room, name, owner_id=plan['owner'],
                                                   source=f"plan:{plan['id']}", mode=mode):
                complete = False
                continue
        except discord.NotFound:
            pass  # Discord has already removed the target room.
        except (discord.HTTPException, DirectoryUnavailable, OSError, sqlite3.Error):
            log.warning('Community room name pending for plan %s', plan['id'], exc_info=True)
            complete = False
            continue
        cog.book.community_room_synced(plan['id'], room_id, plan)
    return complete
