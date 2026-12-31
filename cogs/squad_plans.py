"""One form, one card: future squads without voice presence or subscription pings."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from types import SimpleNamespace
from weakref import WeakSet, WeakValueDictionary

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from core import squad_modes
from core.card_navigation import MainMenuButton, MainMenuView
from core.channel_names import plain_channel_name
from features.squad_game_chat import (
    GAME_CHATS, GAME_PARENTS, SPORTS, carry_chat, chat_identity,
    game_chat_destination, pinned_chat, reserved_channel,
)
from features.game_routing import central_destination, route_table, voice_destination
from features.wording import modal_copy as wording_modal, view_copy as wording_view
from core.permissions import is_admin_or_helper, is_server_admin, is_verified_member
from core.storage_paths import DATA_DIR
from core.ui import SafeModal, SafeView
from features.community_outcomes import test_channel
from features.member_names import member_label, plain_name
from features.plan_assembly_ui import (AssemblyView, add_assembly_buttons, add_preference_button,
                                      authorize_assembly, voice_link)
from features.plan_community import edit_plan_community, sync_community_rooms
from features.plan_live import same_room
from features.plan_rescue import Rescue
from features.squad_community import add_community_details, add_community_field, matching_community
from features.squad_plans import ACTIVE, HK, PLAY_STYLES, PlanBook, confirmed, context_line, counts, deadline, linked, parse_start

log = logging.getLogger(__name__)
TARGET = discord.Object(id=config.GUILD_ID)
NONE = discord.AllowedMentions.none()
PANEL_COPY = '🎮 **約一局**\n現在玩或約定時間，填好遊戲、模式及人數，讓其他人按卡加入。'
RESCUE_STALE = '無法確認約局或權限，請從原卡重新開啟名單。'
MANAGE_LABEL = '名單／修改／取消'
CANCEL_STALE = '約局或權限已變更，或確認已逾時。未取消約局，請重新開啟原卡。'
CANCEL_INVALID = '此確認已失效，請查看原卡。'
CANCEL_PROMPT = ('**要取消整場約局嗎？**\n{game} · <t:{start}:F>\n'
                 '取消後，所有參加者的報名都會失效。60 秒內未確認，約局會保留。')


PRIVATE_HK = {
    CANCEL_STALE: '約局或權限有變，或者確認已過時。今次冇取消約局，請喺原卡重新開啟名單。',
    CANCEL_INVALID: '呢個確認已經失效，請睇返原卡。',
    CANCEL_PROMPT: ('**要取消成場約局嗎？**\n{game} · <t:{start}:F>\n'
                    '取消之後，所有參加者嘅報名都會失效。60 秒內冇確認就會保留約局。'),
    '已取消約局。': '已經取消咗約局。',
    '已取消約局，原卡暫時未能更新。': '已經取消咗約局，原卡暫時更新唔到。',
    '已保留約局。': '已經保留咗約局。',
    RESCUE_STALE: '核對唔到約局或者權限，請喺原卡重新開啟名單。',
    '選擇常用選項，或自行填寫。時間為香港／台灣時間。確認後才會發布。': '可以揀常用選項，亦可以自己填。時間用香港／台灣時間，確認後先會發布。',
    '你的常用玩法（可修改）': '你常用嘅玩法（可以改）',
    '本局開局時提醒我：由你主動開啟，可隨時取消。': '呢局開局時提我：由你自己開啟，隨時可以取消。',
    '請從原卡開啟自己的提醒設定。': '請喺原卡開啟自己嘅提醒設定。',
    '已開啟本局開局提醒。': '已開啟呢局開局提醒。',
    '已取消本局開局提醒。': '已取消呢局開局提醒。',
    '請先報名或重新確認此約局。': '請先報名或重新確認呢個約局。',
    '本局已開始；不會補發開局提醒。': '呢局已開始，唔會補發開局提醒。',
    '選擇尚欠人數；下一步可修改遊戲、平台／模式及原有人數。': '揀尚欠人數；下一步可以改遊戲、平台／模式同原有人數。',
    '請重新開啟自己的約局選單。': '請重新開啟自己嘅約局選單。',
}


def private_copy(member, content):
    from features.language_preferences import language
    return PRIVATE_HK.get(content, content) if language(member) == 'hk' else content


def can_read(interaction, channel=None):
    channel = interaction.channel if channel is None else channel
    return (interaction.guild_id == config.GUILD_ID
            and isinstance(channel, discord.TextChannel)
            and (is_verified_member(interaction.user) or is_server_admin(interaction.user))
            and channel.permissions_for(interaction.user).view_channel
            and channel.permissions_for(interaction.user).read_message_history)


def allowed(interaction, channel=None):
    channel = interaction.channel if channel is None else channel
    return (interaction.guild_id == config.GUILD_ID
            and isinstance(channel, discord.TextChannel)
            and (is_verified_member(interaction.user) or is_server_admin(interaction.user))
            and channel.permissions_for(interaction.user).view_channel
            and channel.permissions_for(interaction.user).send_messages)


def _check_lounge_writer(guild, user_id, channel):
    """Recheck gateway changes since the REST reads, under the plan lock."""
    if channel.id != config.PUBLIC_CHAT_CHANNEL_ID:
        return
    from features.lounge_voice import public_chat
    current = guild.get_channel(channel.id)
    user = guild.get_member(user_id)
    actor = SimpleNamespace(guild_id=guild.id, user=user, channel=current)
    if (not public_chat(current) or current.category_id != channel.category_id
            or not user or user.bot or user.pending or user.is_timed_out()
            or not can_read(actor) or not allowed(actor)):
        raise ValueError('原頻道目前無法發起約局。')
    perms = current.permissions_for(guild.me) if guild.me else None
    if not perms or not all((perms.view_channel, perms.send_messages, perms.embed_links, perms.read_message_history)):
        raise ValueError('Bot 需要查看、發訊息、嵌入連結及讀取歷史權限。')


def game_hint(channel):
    return squad_modes.category_game(channel)


def _pinned_destination(cog, channel):
    if not pinned_chat(channel):
        return False
    if channel.id not in SPORTS and not reserved_channel(channel):
        return True
    from features.squad_chat_prompt import configured_game
    return bool(getattr(cog, 'bot', None) and configured_game(cog, channel))


def squad_channel(channel, cog=None):
    from features.lounge_voice import public_chat
    if not isinstance(channel, discord.TextChannel) or getattr(channel, 'category_id', None) == config.TEMPLATE_CATEGORY_ID:
        return False
    if channel.id == config.PUBLIC_CHAT_CHANNEL_ID:
        return public_chat(channel)
    if channel.id in GAME_CHATS or channel.category_id in GAME_PARENTS or reserved_channel(channel):
        return _pinned_destination(cog, channel)
    if game_chat_destination(channel):
        return True
    return ('測試' in getattr(getattr(channel, 'category', None), 'name', '')
            and plain_channel_name(channel.name).endswith('體驗交流'))


def same_chat_destination(cog, initial, channel, *, scheduled_guild=None):
    if getattr(channel, 'id', None) == config.PUBLIC_CHAT_CHANNEL_ID:
        return initial is None and squad_channel(channel, cog)
    # Legacy scheduled chats depend on their original prefix. The REST copy
    # can predate a gateway update during role or bot permission reads.
    if scheduled_guild is not None and initial and not initial.strict:
        lookup = getattr(scheduled_guild, 'get_channel', None)
        if lookup is None:
            lookup = getattr(getattr(cog, 'bot', None), 'get_channel', None)
        cached = lookup(initial.destination[0]) if lookup else None
        return all(squad_channel(ch, cog) and ch.guild.id == scheduled_guild.id
                   and chat_identity(ch) == initial for ch in (channel, cached))
    current = chat_identity(channel)
    if not any(route and route.strict for route in (initial, current)):
        return True
    if not initial or not current or initial.destination != current.destination:
        return False
    from features.central_layout import layout_for
    layout = layout_for(getattr(channel, 'guild', None))
    if layout and (layout.reserved(channel) or any(g.chat_id == channel.id for g in layout.games)):
        guild = scheduled_guild or channel.guild
        cached = guild.get_channel(channel.id)
        if (not cached or cached.guild.id != channel.guild.id or chat_identity(cached) != initial
                or not _pinned_destination(cog, cached)):
            return False
    return _pinned_destination(cog, channel)


class PlanChannelView(SafeView):
    """Choose only a destination the member and bot can currently use."""
    def __init__(self, cog, owner_id, channels, *, instant=False, frequent=()):
        super().__init__(timeout=180)
        self.cog, self.owner_id = cog, owner_id
        destinations = {ch.id: chat_identity(ch) for ch in channels}
        # Discord permits 25 options per select; use separate rows if needed.
        for offset in range(0, len(channels), 25):
            select = discord.ui.Select(placeholder='選擇組隊頻道', options=[
                discord.SelectOption(label=channel.name[:100], value=str(channel.id),
                                     description='你常用的約局頻道' if channel.id in frequent else None)
                for channel in channels[offset:offset + 25]
            ])
            async def choose(interaction, select=select):
                if interaction.user.id != self.owner_id:
                    await interaction.response.send_message('請用 /menu 開啟自己的約局選單。', ephemeral=True)
                    return
                cid = int(select.values[0])
                channel = interaction.guild.get_channel(cid) if interaction.guild else None
                if (cid not in destinations or not squad_channel(channel, self.cog) or channel.id != cid
                        or not same_chat_destination(self.cog, destinations[cid], channel,
                                                     scheduled_guild=None if instant else interaction.guild)
                        or not allowed(interaction, channel)):
                    await interaction.response.send_message('此頻道已無法使用，請重新開啟 /menu。', ephemeral=True)
                    return
                await open_creation(interaction, self.cog, channel, instant=instant, initial=destinations[cid])
            select.callback = choose
            self.add_item(select)


def owner_text(plan, guild):
    label = plan.get('owner_label')
    if not isinstance(label, str) or not label.strip():
        lookup = getattr(guild, 'get_member', None)
        label = member_label(lookup(plan['owner'])) if lookup else ''
    if not label:
        return f"用戶 ID {plan['owner']}"
    return plain_name(label)


def card(plan, guild=None, *, community=None):
    accepted = confirmed(plan)
    total = plan['party'] + len(accepted)
    state = {'open': '預約中', 'due': '招募中' if plan.get('instant') else '待開局',
             'gathering': '集合中', 'live': '語音已開局', 'history': '歷史預約・開局情況未核實',
             'expired': '未開局', 'ended': '已結束', 'started': '已到開始時間', 'cancelled': '已取消'}[plan['status']]
    if plan['status'] in {'open', 'due'} and plan['capacity'] is not None and total >= plan['capacity']:
        state += '・報名名額已滿'
    safe = discord.utils.escape_markdown
    embed = discord.Embed(title=f"📅 {safe(plan['game'])} · {state}", colour=0x5865F2)
    embed.description = f"🕙 <t:{plan['start']}:F> · <t:{plan['start']}:R>"
    if plan.get('recruit_rank') and plan['status'] in {'open', 'due', 'gathering', 'live'}:
        from features.recruit_rank import describe, ladder
        rank = describe(plan['recruit_rank'], ladder(plan['game'], plan['mode']))
        if rank:
            embed.description += f"\n🏅 發起人排位（自報） · {rank}"
    if plan.get('play_style') in PLAY_STYLES:
        embed.add_field(name='約局風格', value=PLAY_STYLES[plan['play_style']], inline=False)
    if preferences := context_line(plan):
        embed.add_field(name='組隊偏好', value=preferences, inline=False)
    target = f"／{plan['capacity']}" if plan['capacity'] is not None else ''
    if plan['status'] in ACTIVE:
        remaining = max(0, plan['capacity'] - total) if plan['capacity'] is not None else None
        embed.description += f'\n🙋 尚欠 {remaining} 人' if remaining is not None else '\n🙋 招募人數不限'
    embed.description += f"\n🎮 平台／模式：{safe(plan['mode']) if plan['mode'] else '未填寫'}"
    embed.add_field(name=f'👥 預計 {total}{target} 人',
                    value=f"發起人原有 {plan['party']} 人（包括自己）\n按卡確認 {len(accepted)} 人 · 稍後到 {len(set(accepted) & set(plan.get('late', [])))} 人"
                    + (f"\n待重新確認 {len(plan.get('unconfirmed', []))} 人" if plan.get('unconfirmed') else ''), inline=False)
    # Keep the participant roster behind the private list button.
    embed.add_field(name='發起人', value=owner_text(plan, guild), inline=True)
    if community is not None and plan['status'] in ACTIVE:
        add_community_field(embed, community)
    if plan.get('voice') and plan['status'] in {'gathering', 'live'}:
        embed.add_field(name='本局語音', value=f"<#{plan['voice']}>", inline=False)
    if plan.get('footprint'):
        url = f"https://discord.com/channels/{plan['guild']}/{plan['channel']}/{plan['footprint']}"
        embed.add_field(name='本局足跡', value=f'[查看語音足跡]({url})', inline=False)
    from features.plan_delivery import event_url
    event = event_url(plan)
    if event:
        embed.add_field(name='約定活動', value=f'[查看活動]({event}) · 有興趣不等於報名', inline=False)
    if plan.get('assembly') and plan['status'] in ACTIVE:
        if plan['status'] == 'due' and not plan['assembly'].get('opened'):
            detail = f"等候開局 {len(plan['assembly']['waiting'])} 人。發起人可按「確認開局」。"
            if plan['assembly']['host']:
                detail += '預約時間五分鐘後，隊友可催開一次。'
            embed.add_field(name='集合', value=detail, inline=False)
        footer = '選擇到時提醒，Bot 會在本頻道 @ 你。只報名或登記等候均不計語音出席。'
    else:
        footer = '原有隊友無需重複報名 · 報名不等於到場'
    if plan['status'] in {'open', 'due'}:
        footer += (f'\n「{MANAGE_LABEL}」內，發起人可修改、開局或取消整場，管理員也可取消。'
                   '參加者只想離開請按「退出」。')
    embed.set_footer(text=footer)
    return embed


class PlanForm(SafeModal):
    def __init__(self, cog, channel, plan=None, *, instant=False, seed=None, confirmed=False,
                 delivery_options=None, assembly_host=None, community_key=None, pre_create=None, rescue=None, recruit_rank=None,
                 team_context=None):
        self.team_context = team_context if confirmed and not plan else None
        self.recruit_rank = recruit_rank if confirmed and not plan else None
        self.pre_create = pre_create
        self.rescue = rescue
        super().__init__(title='約一局' if plan is None else '修改約局')
        self.cog, self.channel_id, self.plan_id = cog, channel.id, plan and plan['id']
        self.initial_chat = chat_identity(channel)
        self.instant = instant or bool(plan and plan.get('instant'))
        self.confirmed, self.delivery_options = confirmed, delivery_options
        self.assembly_host = assembly_host
        self.community_key = community_key
        self.play_style = (plan or seed or {}).get('play_style')
        self.game = discord.ui.TextInput(default=plan['game'] if plan else (seed or {}).get('game', game_hint(channel)), max_length=80)
        self.start = discord.ui.TextInput(placeholder='2130 或 21:30；其他日子例如「明天 21:30」',
            default=datetime.fromtimestamp(plan['start'], HK).strftime('%Y-%m-%d %H:%M') if plan else (seed or {}).get('start'), max_length=30)
        self.mode = discord.ui.TextInput(placeholder=('例如 TW／積分對戰、TW／雙人搭檔，排位在預覽選填' if game_hint(channel) == squad_modes.TFT
            else '例如 PS5／Clubs、PC／征服、跨平台／REC'),
            default=plan['mode'] if plan else (seed or {}).get('mode', ''), required=False, max_length=80)
        self.party = discord.ui.TextInput(default=str(plan['party']) if plan else str((seed or {}).get('party', 1)), max_length=2)
        self.missing = discord.ui.TextInput(required=False, max_length=2,
            default=str(plan['capacity'] - plan['party']) if plan and plan['capacity'] else str((seed or {}).get('missing', '')))
        action = ('送出後會更新原卡。' if plan else
                  '送出後會先顯示私人預覽，確認後才會發布。' if not confirmed else None)
        # A seeded historical plan may use a more specific game title.
        category_game = game_hint(channel)
        if not category_game:
            self.add_item(discord.ui.Label(text='遊戲', component=self.game, description=action))
        else:
            self.title = f'{self.title} · {category_game}'
        if not instant or plan:
            self.add_item(discord.ui.Label(text='開始時間（24 小時制）', component=self.start,
                                           description='只填時間即為今天。香港／台灣時間（UTC+8），可預約未來 14 天。'))
        self.add_item(discord.ui.Label(text='平台／模式（選填）', component=self.mode,
                                       description=action if category_game else None))
        self.add_item(discord.ui.Label(text='已有人數（包括自己）', component=self.party))
        self.add_item(discord.ui.Label(text='尚欠人數（選填，留空不限）', component=self.missing))

    def destination_valid(self, guild, channel):
        return same_chat_destination(self.cog, self.initial_chat, channel,
                                     scheduled_guild=None if self.instant else guild)

    async def on_submit(self, interaction):
        from features.plan_services import fresh_source, source, AccessError
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if self.rescue:
                plan = self.cog.book.get(self.plan_id)
                if not self.rescue.current(plan, interaction, self.cog.book.clock()):
                    raise AccessError('changed')
                member, channel = await source(self.cog, interaction.guild, interaction.user.id, plan)
            else:
                member, channel = await fresh_source(interaction.guild, interaction.user.id, self.channel_id)
        except (AccessError,discord.HTTPException,OSError):
            error = private_copy(interaction.user, RESCUE_STALE) if self.rescue else '無法核對原頻道權限，未發起約局。'
            await interaction.edit_original_response(content=error, view=None)
            return
        from types import SimpleNamespace
        if not allowed(SimpleNamespace(guild_id=interaction.guild_id,user=member,channel=channel)):
            await interaction.edit_original_response(content='原頻道目前無法發起約局。', view=None)
            return
        if channel is None or not allowed(interaction, channel) or (self.plan_id and interaction.channel_id != self.channel_id):
            await interaction.edit_original_response(content='請在可發言的遊戲文字頻道使用。', view=None)
            return
        try:
            party, capacity = counts(self.party.value, self.missing.value)
            game = self.game.value.strip()
            if not game:
                raise ValueError('請填遊戲名稱。')
            old = self.cog.book.get(self.plan_id) if self.plan_id else None
            unchanged = old and self.start.value == datetime.fromtimestamp(old['start'], HK).strftime('%Y-%m-%d %H:%M')
            if unchanged:
                start = old['start']
            elif self.instant and not self.plan_id:
                start = int(self.cog.book.clock())
            else:
                start = parse_start(self.start.value)
            changes = dict(game=game, mode=self.mode.value.strip(), start=start, party=party, capacity=capacity)
        except ValueError as exc:
            await interaction.edit_original_response(content=str(exc), view=None)
            return
        if not self.plan_id and not self.confirmed:
            if not self.destination_valid(interaction.guild, channel):
                await interaction.edit_original_response(content='組隊頻道已變更，請重新選擇。', view=None)
                return
            from features.plan_delivery_ui import Draft
            view = Draft(self.cog, channel, interaction.user,
                         dict(changes, instant=self.instant, play_style=self.play_style), self.delivery_options)
            carry_chat(view, self.initial_chat)
            await interaction.edit_original_response(content=view.summary(), view=view, allowed_mentions=NONE)
            return
        async with self.cog.lock:
            try:
                if self.plan_id:
                    p = self.cog.book.get(self.plan_id)
                    if self.rescue and not self.rescue.current(p, interaction, self.cog.book.clock()):
                        raise ValueError(private_copy(interaction.user, RESCUE_STALE))
                    if not p or p['channel'] != channel.id:
                        raise ValueError('找不到此約局。')
                    if linked(p):
                        raise ValueError('已連接語音，請從原卡「名單／房控」修改。')
                    _check_lounge_writer(interaction.guild, interaction.user.id, channel)
                    p = self.cog.book.act(self.plan_id, interaction.user.id, 'edit', changes=changes)
                    refreshed = await self.cog.refresh(p)
                else:
                    from copy import copy
                    bot_member=copy(await interaction.guild.fetch_member(interaction.guild.me.id))
                    bot_member.guild=channel.guild
                    perms = channel.permissions_for(bot_member)
                    if not all((perms.view_channel, perms.send_messages, perms.embed_links, perms.read_message_history)):
                        raise ValueError('Bot 需要查看、發訊息、嵌入連結及讀取歷史權限。')
                    teams = self.cog.bot.get_cog('Teams') if getattr(self.cog, 'bot', None) else None
                    if self.instant and teams and any(s.leader_id == interaction.user.id and not s.cancelled
                            and not teams.is_state_expired(s) for s in teams.states.values()):
                        raise ValueError('你仍有舊版即時招募，請先完成該局；原有卡片仍可使用。')
                    community = matching_community(getattr(self.cog, 'bot', None), self.community_key, game)
                    if self.community_key and community is None:
                        raise ValueError('所選公會已無法查閱或遊戲不符，請重新開啟草稿選擇公會。')
                    # Revalidate a proposal under the existing writer lock, with no await before creation.
                    rank = self.recruit_rank
                    if rank is not None:
                        from features.recruit_rank import describe, ladder
                        if (not describe(rank, ladder(game, changes['mode']))
                                or (game_hint(channel) and game_hint(channel) != game)):
                            raise ValueError('排位與遊戲或玩法不符，請重新開啟招募。')
                    if not self.destination_valid(interaction.guild, channel):
                        raise ValueError('組隊頻道已變更，請重新選擇。')
                    if self.pre_create is not None:
                        self.pre_create(channel, start)
                    _check_lounge_writer(interaction.guild, interaction.user.id, channel)
                    p = self.cog.book.create(guild=interaction.guild_id, channel=channel.id,
                        owner=interaction.user.id, owner_label=member_label(member), instant=self.instant,
                        analytics_test=test_channel(channel), delivery_options=self.delivery_options,
                        assembly_host=self.assembly_host, community_key=self.community_key,
                        play_style=self.play_style, team_context=self.team_context, **changes)
                    # Persist the posting attempt first. An ambiguous send is never replayed.
                    posted = dict(p, status='due' if self.instant else 'open')
                    if rank:
                        posted['recruit_rank'] = rank
                    view = PlanView(self.cog, posted, show_community=community is not None)
                    message = await channel.send(embed=card(posted, interaction.guild, community=community), view=view, allowed_mentions=NONE)
                    self.cog.book.publish(p['id'], message.id, **({'recruit_rank': rank} if rank else {}))
                    refreshed = True
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
        await interaction.followup.send('已更新約局。' if self.plan_id else f'約局已發到 {channel.mention}，其他人可以按卡加入。', ephemeral=True,
            allowed_mentions=NONE)
        if not refreshed:
            await interaction.followup.send('資料已儲存，但未能確認原卡已更新；請查看我的約局。', ephemeral=True)
        if not self.plan_id and getattr(self.cog, 'bot', None):
            from features.member_activity import complete_task
            await complete_task(self.cog.bot, interaction, 'team')


class PlanView(SafeView):
    def __init__(self, cog, plan, *, show_community=None):
        super().__init__(timeout=None)
        self.cog, self.key = cog, plan['id']
        assembly = plan.get('assembly')
        generation = assembly['generation'] if assembly else None
        joins = [('join', '🙋 我參加', discord.ButtonStyle.success)]
        before_start = bool(assembly and cog.book.clock() < plan['start'])
        if assembly and plan['status'] in ACTIVE:
            due_label = '⏰ 我參加，到時提醒我' if before_start else '到時提醒已截止'
            joins = [('join_due', due_label, discord.ButtonStyle.success),
                     ('join_only', '只報名' if before_start else '🙋 我參加', discord.ButtonStyle.secondary)]
        for action, label, style in [*joins, ('late', '稍後到', discord.ButtonStyle.secondary),
                                     ('manage', MANAGE_LABEL, discord.ButtonStyle.secondary)]:
            if action == 'manage' and plan['status'] not in ACTIVE:
                label = '查看名單'
            elif action == 'manage' and linked(plan):
                label = '名單／房控'
            version = generation if action != 'manage' else None
            suffix = f':{version}' if version is not None else ''
            button = discord.ui.Button(label=label, style=style, custom_id=f"plan:{self.key}:{action}{suffix}",
                                       disabled=(action != 'manage' and plan['status'] not in ACTIVE
                                                 or action == 'join_due' and not before_start))
            async def callback(interaction, action=action, version=version):
                await self.handle(interaction, action, generation=version)
            button.callback = callback
            self.add_item(button)
        # Keep the previous public leave custom ID routable on old posted cards.
        leave = discord.ui.Button(label='退出', custom_id=f'plan:{self.key}:leave', row=1,
                                  disabled=plan['status'] not in ACTIVE)
        leave.callback = lambda interaction: self.handle(interaction, 'leave')
        self.add_item(leave)
        if plan['status'] in ACTIVE:
            reminder = discord.ui.Button(label='本局提醒', custom_id=f'plan:{self.key}:reminder', row=1)
            reminder.callback = lambda interaction: self.handle(interaction, 'reminder')
            self.add_item(reminder)
            if plan.get('community_key') and show_community is None:
                show_community = matching_community(cog.bot, plan['community_key'], plan['game'])
            if plan.get('community_key') and show_community:
                add_community_details(self, cog.bot, plan['community_key'],
                                      custom_id=f"plan:{self.key}:community", row=1)
        if plan.get('voice') and plan['status'] in {'gathering', 'live'}:
            self.add_item(voice_link(plan, row=0))
        if assembly:
            add_assembly_buttons(self, cog, plan, surface='card')
        if plan['status'] not in ACTIVE:
            again = discord.ui.Button(label='再約一局', custom_id=f'plan:{self.key}:again', row=1)
            again.callback = lambda interaction: self.handle(interaction, 'again')
            self.add_item(again)
        # Navigation belongs to the viewer, independent of this plan's lifecycle.
        self.add_item(MainMenuButton(row=3))

    async def handle(self, interaction, action, *, generation=None):
        p = self.cog.book.get(self.key)
        permitted = can_read(interaction) if action == 'manage' else allowed(interaction)
        if (not p or p['guild'] != interaction.guild_id
                or p['channel'] != interaction.channel_id or p['message'] != interaction.message.id):
            await interaction.response.send_message('你無法操作此約局卡。', ephemeral=True)
            return
        community_staff = False
        reply = interaction.response.send_message
        if (action == 'manage' and interaction.user.id != p['owner']
                and is_admin_or_helper(interaction.user)
                and p.get('voice') and p['status'] in {'gathering', 'live'}):
            await interaction.response.defer(ephemeral=True, thinking=True)
            reply = interaction.followup.send
            from features.plan_community import community_context
            from features.plan_services import AccessError
            try:
                _, community_staff = await community_context(self.cog, interaction, p)
            except AccessError:
                pass
            # A withdrawal or a replacement card may have arrived during the staff lookup.
            p = self.cog.book.get(self.key)
            if (not p or p['guild'] != interaction.guild_id or p['channel'] != interaction.channel_id
                    or p['message'] != interaction.message.id):
                await reply('此約局卡已變更，請重新開啟。', ephemeral=True)
                return
            permitted = can_read(interaction)
        if not permitted:
            if community_staff:
                await reply('可協助設定本局語音房的公會。',
                    view=CommunityManageView(self.cog, self.key), ephemeral=True, allowed_mentions=NONE)
            else:
                await reply('你無法操作此約局卡。', ephemeral=True)
            return
        if action == 'reminder':
            await interaction.response.send_message(private_copy(interaction.user, '本局開局時提醒我：由你主動開啟，可隨時取消。'),
                view=ReminderView(self.cog, self.key, interaction.user), ephemeral=True)
            return
        if action == 'manage':
            active = p['status'] in ACTIVE
            from features.plan_roster import OnTimeButton, RosterPages, roster_page
            from features.plan_positions import PositionsFull, eligible
            from features.plan_positions_ui import PositionPanel, STALE, authorize, destination
            from features.squad_plans import can_mark_on_time
            punctual = (active and p.get('assembly') and allowed(interaction)
                        and can_mark_on_time(p, interaction.user.id, self.cog.book.clock()))
            positions = None
            position_request = (active and p['channel'] == config.FC_WELCOME_PILOT_CHANNEL_ID
                                and eligible(p, interaction.user.id, self.cog.book.clock())
                                and destination(interaction.channel))
            if (position_request or punctual) and not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
            if position_request:
                if not await authorize(self.cog, interaction, p):
                    await interaction.edit_original_response(content=STALE, allowed_mentions=NONE)
                    return
                try:
                    positions = self.cog.book.positions.apply(self.cog.book, p, interaction.user.id)
                except PositionsFull:
                    pass  # The regular roster and host controls remain available.
                else:
                    if positions is None:
                        await interaction.edit_original_response(content=STALE, allowed_mentions=NONE)
                        return
            embeds, page, last = roster_page(interaction.guild, p)
            owner = interaction.user.id == p['owner']
            rescue = None
            if active and owner and allowed(interaction):
                rescue = Rescue.offer(p, interaction.user.id, self.cog.book.clock())
            view = ManageView(self.cog, self.key, owner, is_server_admin(interaction.user),
                              community_staff=community_staff, rescue=rescue, plan=p) if active else MainMenuView()
            if punctual:
                view.on_time = OnTimeButton(view, interaction.user.id, interaction.channel.category_id)
                view.add_item(view.on_time)
            controls = {'view': view}
            if not last:
                controls['embeds'] = embeds
            summary = roster_summary(p, owner)
            if rescue:
                summary += '\n' + rescue.prompt(interaction.user)
            if positions:
                ticket, distribution = positions
                view.positions = PositionPanel(view, interaction.user.id, ticket)
                summary += '\n\n' + distribution
            if punctual and not view.on_time.current(interaction, p):
                await interaction.edit_original_response(content=STALE, allowed_mentions=NONE)
                return
            if position_request or punctual:
                # The deferred original retains its guild for the later voice controls.
                private = await interaction.edit_original_response(content=summary, **controls, allowed_mentions=NONE)
                if positions and private.flags.ephemeral:
                    view.positions.message_id = private.id
                if punctual and private.flags.ephemeral:
                    view.on_time.loading = bool(last)
                    view.on_time.message_id = private.id
            else:
                response = await reply(summary, **controls, ephemeral=True, allowed_mentions=NONE)
                private = getattr(response, 'resource', None)
            if active and owner and p['status'] != 'live':
                # Only this fresh ephemeral reply is editable. Never use the
                # component's source message (the public recruitment card).
                if (isinstance(private, discord.InteractionMessage) and private.flags.ephemeral
                        and private.id != p['message']):
                    view.watch(private)
            if active and interaction.user.id in p['members']:
                await interaction.followup.send(private_copy(interaction.user, '本局開局時提醒我：由你主動開啟，可隨時取消。'),
                    view=ReminderView(self.cog, self.key, interaction.user), ephemeral=True)
            if last:
                if punctual and not view.on_time.current(interaction, p):
                    return
                pages = RosterPages(self.cog, p, interaction.user.id, page, last)
                roster = await interaction.followup.send(
                    f'隊友名單 · 1/{last + 1}', embeds=embeds, view=pages,
                    ephemeral=True, allowed_mentions=NONE, wait=True)
                if punctual and private.flags.ephemeral and roster.flags.ephemeral:
                    view.on_time.roster = roster
                    view.on_time.loading = False
            return
        if action == 'again':
            await interaction.response.send_modal(wording_modal(interaction.user, PlanForm(self.cog, interaction.channel, seed=p)))
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.cog.lock:
            try:
                from features.plan_services import source, AccessError
                member,channel=await source(self.cog,interaction.guild,interaction.user.id,self.cog.book.get(self.key))
                from types import SimpleNamespace
                if not allowed(SimpleNamespace(guild_id=interaction.guild_id,user=member,channel=channel)):
                    raise ValueError('原頻道權限已變更。')
                p = self.cog.book.act(self.key, interaction.user.id, action, generation=generation)
            except AccessError:
                await interaction.followup.send('原卡目前無法使用，未變更報名。',ephemeral=True)
                return
            except ValueError as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            refreshed = await self.cog.refresh(p)
        confirmations = {'join': '已加入。原有隊友請勿重複報名。可在下方設定開局提醒。',
                         'join_due': '已報名。到時會在原頻道 @ 你集合。',
                         'join_only': '已報名。' if self.cog.book.clock() >= p['start'] else '已報名。預約時間到時不會 @ 你。',
                         'late': '已登記稍後到。可在下方設定本局提醒。'}
        await interaction.followup.send(confirmations.get(action, '已退出，已撤回本局提醒。')
            + ('' if refreshed else '資料已儲存，但未能確認原卡已更新；請查看我的約局。'), ephemeral=True,
            **({'view': ReminderView(self.cog, self.key, interaction.user)} if action in confirmations else {}))


class ReminderView(SafeView):
    def __init__(self, cog, key, owner):
        super().__init__(timeout=180)
        self.cog, self.key, self.owner = cog, key, owner.id
        from features.language_preferences import language
        hk = language(owner) == 'hk'
        p = cog.book.get(key)
        add_preference_button(self, cog, p, owner)
        enabled = owner.id in p.get('reminders', [])
        for action, label in [('remind_on', '本局開局時提醒我'), ('remind_off', '取消本局提醒')]:
            if hk:
                label = '呢局開局時提我' if action == 'remind_on' else '取消呢局提醒'
            button = discord.ui.Button(label=label, disabled=enabled if action == 'remind_on' else not enabled)
            async def callback(i, action=action):
                if i.user.id != self.owner:
                    await i.response.send_message('請開啟自己的提醒設定。',ephemeral=True);return
                from features.plan_services import PersonalReminders
                result=await PersonalReminders(self.cog).set_for_member(i.guild,self.owner,self.key,
                    enabled=action=='remind_on',expected_version=str(p.get('revision',0)))
                if result['status']!='updated':
                    await i.response.send_message('設定未更新，請從原卡重新開啟。',ephemeral=True);return
                await i.response.edit_message(content=private_copy(i.user,'已開啟本局開局提醒。' if action=='remind_on' else '已取消本局開局提醒。'),
                    view=ReminderView(self.cog,self.key,i.user))
            button.callback = callback
            self.add_item(button)


async def open_creation(interaction, cog, channel, *, instant=False, initial=None):
    game = game_hint(channel)
    starts, setup = (), None
    if not instant and can_read(interaction, channel):
        starts, setup = cog.book.start_suggestions(interaction.guild_id, channel.id, interaction.user.id, game=game)
    if game in squad_modes.PLAN_MODES:
        view = GameModeChoices(cog, channel, interaction.user.id, instant, game, starts=starts, setup=setup)
        carry_chat(view, initial)
        content = f"{game} · 選擇組隊玩法" + personal_hint(interaction.user, setup)
        await interaction.response.send_message(content, view=view, ephemeral=True, allowed_mentions=NONE)
    elif instant:
        await interaction.response.send_message(private_copy(interaction.user, '選擇尚欠人數；下一步可修改遊戲、平台／模式及原有人數。'),
            view=carry_chat(InstantChoices(cog, channel, interaction.user.id), initial), ephemeral=True)
    elif starts or setup:
        seed = dict(game=setup[0], mode=setup[1]) if setup else {}
        await scheduled_choices(interaction, cog, channel, starts, seed, setup=setup, initial=initial)
    else:
        await interaction.response.send_modal(wording_modal(interaction.user, carry_chat(PlanForm(cog, channel), initial)))


def personal_hint(member, setup):
    if not setup:
        return ''
    details = ' · '.join(discord.utils.escape_markdown(discord.utils.escape_mentions(v)) for v in setup)
    return '\n' + private_copy(member, '你的常用玩法（可修改）') + f'：{details}'


async def scheduled_choices(interaction, cog, channel, starts, seed, *, setup=None, initial=None):
    content = private_copy(interaction.user, '選擇常用選項，或自行填寫。時間為香港／台灣時間。確認後才會發布。')
    view = ScheduledChoices(cog, channel, interaction.user.id, starts, seed, personal=bool(setup))
    carry_chat(view, initial)
    await interaction.response.send_message(content + personal_hint(interaction.user, setup),
                                            view=view, ephemeral=True, allowed_mentions=NONE)


class ScheduledChoices(SafeView):
    def __init__(self, cog, channel, owner, starts, seed, *, personal):
        super().__init__(timeout=180)
        self.cog, self.channel_id, self.owner = cog, channel.id, owner
        self.initial_chat = chat_identity(channel)
        self.game = game_hint(channel)
        for start in starts:
            # Pin the date on display; a click after midnight cannot change it.
            self.add_choice(start.strftime('%d/%m %H:%M'), dict(seed, start=start.strftime('%Y-%m-%d %H:%M')))
        if personal:
            self.add_choice('我的常用玩法', seed)
        self.add_choice('自行填寫', {} if personal else seed)

    def add_choice(self, label, seed):
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)

        async def choose(i):
            channel = i.guild.get_channel(self.channel_id) if i.guild else None
            if (i.user.id != self.owner or not squad_channel(channel, self.cog) or self.game != game_hint(channel)
                    or not same_chat_destination(self.cog, self.initial_chat, channel, scheduled_guild=i.guild)
                    or not can_read(i, channel) or not allowed(i, channel)):
                await i.response.send_message(private_copy(i.user, '請重新開啟自己的約局選單。'), ephemeral=True)
                return
            form = carry_chat(PlanForm(self.cog, channel, seed=seed), self.initial_chat)
            await i.response.send_modal(wording_modal(i.user, form))

        button.callback = choose
        self.add_item(button)


class GameModeChoices(SafeView):
    def __init__(self, cog, channel, owner, instant, game, *, starts=(), setup=None):
        super().__init__(timeout=180)
        self.initial_chat = chat_identity(channel)
        modes = [(mode, mode) for mode in squad_modes.PLAN_MODES[game]]
        if setup and setup[1] not in squad_modes.PLAN_MODES[game]:
            modes.append(("我的常用玩法", setup[1]))
        for label, mode in (*modes, ("自訂玩法", "")):
            button = discord.ui.Button(label=label)
            if setup and mode == setup[1]:
                button.style = discord.ButtonStyle.primary

            async def choose(i, mode=mode):
                if (i.user.id != owner or not allowed(i, channel) or game_hint(channel) != game
                        or not same_chat_destination(cog, self.initial_chat, channel,
                                                     scheduled_guild=None if instant else i.guild)
                        or ((starts or setup) and not can_read(i, channel))):
                    await i.response.send_message(private_copy(i.user, '請重新開啟自己的約局選單。'), ephemeral=True)
                    return
                duo = game == squad_modes.TFT and mode == squad_modes.DOUBLE_UP
                if instant and not duo:
                    view = carry_chat(InstantChoices(cog, channel, owner, mode=mode), self.initial_chat)
                    await i.response.send_message("選擇尚欠人數", view=view, ephemeral=True)
                    return
                seed = dict(game=game, mode=mode, party=1,
                            missing=1 if duo else "")
                if starts:
                    await scheduled_choices(i, cog, channel, starts, seed, initial=self.initial_chat)
                    return
                form = carry_chat(PlanForm(cog, channel, instant=instant, seed=seed), self.initial_chat)
                await i.response.send_modal(wording_modal(i.user, form))

            button.callback = choose
            self.add_item(button)


class InstantChoices(SafeView):
    def __init__(self, cog, channel, owner, *, mode=""):
        super().__init__(timeout=180)
        self.initial_chat = chat_identity(channel)
        for missing in (1, 2, 3, None):
            button = discord.ui.Button(label=f'欠 {missing} 人' if missing else '自訂')
            async def callback(i, missing=missing):
                if (i.user.id != owner or not allowed(i, channel)
                        or not same_chat_destination(cog, self.initial_chat, channel)):
                    await i.response.send_message(private_copy(i.user, '請重新開啟自己的約局選單。'), ephemeral=True)
                    return
                seed = dict(game=game_hint(channel), mode=mode, party=1, missing=missing or '')
                if missing is None:
                    from features.plan_browse_ui import draft_form
                    form = carry_chat(draft_form(cog, channel, owner, seed), self.initial_chat)
                    await i.response.send_modal(wording_modal(i.user, form))
                else:
                    from features.plan_browse_ui import InstantDraft
                    view = carry_chat(InstantDraft(cog, channel, owner, seed, i.user), self.initial_chat)
                    await i.response.send_message(view.summary(),view=view,ephemeral=True)
            button.callback = callback
            self.add_item(button)


class CommunityManageView(SafeView):
    """Only community selection for staff without ordinary roster access."""
    def __init__(self, cog, key):
        super().__init__(timeout=120)
        self.cog, self.key = cog, key

    @discord.ui.button(label='選擇／移除公會')
    async def community(self, interaction, button):
        await edit_plan_community(self.cog, interaction, self.key)


def roster_summary(plan, owner):
    summary = f"原有 {plan['party']} 人（包括發起人）；按卡加入 {len(plan['members'])} 人。"
    if owner and linked(plan):
        summary += '\n尚欠人數只計招募名額。請加入本局語音房後再改房名或上限。'
    return summary


def update_room_panels(cog, plan):
    """Signal private controls without holding up the voice or delivery path."""
    for panel in list(getattr(cog, 'room_panels', ())):
        if panel.key == plan['id']:
            panel.advance(plan)


class ManageView(SafeView):
    def __init__(self, cog, key, owner, admin, *, community_staff=False, rescue=None, plan=None):
        # Leave the host enough time to connect and wait for voice qualification.
        super().__init__(timeout=600 if owner and linked(plan) else 120)
        self.cog, self.key = cog, key
        self.positions = None
        self.on_time = None
        self.community_staff = community_staff
        self.edit.disabled = not owner
        self.cancel.disabled = not (owner or admin)
        self.start.disabled = not owner
        self.delivery.disabled = not owner
        self.community.disabled = not (owner or community_staff)
        self.rescue = rescue
        self.initial = plan
        self.bound = plan if linked(plan) else None
        if self.bound:
            self.room_buttons(plan)
        if rescue and rescue.until:
            self.match_button = discord.ui.Button(label='同遊戲配對', row=1)
            self.match_button.callback = self.match
            self.add_item(self.match_button)

    def room_buttons(self, plan):
        if plan['status'] == 'live':
            self.remove_item(self.cancel)
        if self.start not in self.children:
            return
        self.remove_item(self.start)
        if not self.edit.disabled:
            self.edit.label = '修改玩法／尚欠人數'
            for kind, label in (('name', '修改房名'), ('limit', '修改語音上限')):
                item = discord.ui.Button(label=label, row=2)
                async def open_room(interaction, kind=kind):
                    await self.open_live(interaction, kind)
                item.callback = open_room
                self.add_item(item)

    def watch(self, private):
        self.private_reply = private
        self.cog.room_panels.add(self)
        # Voice may have started while Discord accepted the original reply.
        self.advance(self.cog.book.get(self.key))

    def current_panel(self, plan):
        if self.bound:
            return same_room(self.bound, plan)
        if not self.initial:
            return False
        fields = ('id', 'guild', 'channel', 'message', 'owner', 'game', 'start', 'mode')
        return (plan and plan['status'] in ACTIVE
                and all(self.initial.get(k) == plan.get(k) for k in fields)
                and self.initial.get('assembly', {}).get('generation') == plan.get('assembly', {}).get('generation'))

    def advance(self, plan):
        if self.is_finished() or not self.current_panel(plan):
            self.cog.room_panels.discard(self)
            return
        if not linked(plan):
            return
        if self.bound is None:
            # A host can start voice from this very panel. Bind once, to the
            # same occurrence, before the first person joins.
            self.bound = plan
            self.rescue = None
            self.timeout = 600
        if plan['status'] == 'live':
            self.bound = plan
            self.cog.room_panels.discard(self)
            self.refresh_task = asyncio.create_task(self.refresh_private(self.private_reply))
            self.private_reply = None

    async def refresh_private(self, private):
        if self.positions:
            async with self.positions.lock:
                self.positions.remove()
                await self._refresh_private(private)
        else:
            await self._refresh_private(private)

    async def _refresh_private(self, private):
        from features.plan_roster import RosterPages, roster_page
        from features.plan_services import AccessError, source
        plan = self.cog.book.get(self.key)
        if self.is_finished() or not same_room(self.bound, plan):
            return
        try:
            member, channel = await source(self.cog, private.guild, plan['owner'], plan)
            current = self.cog.book.get(self.key)
            if (self.is_finished() or not same_room(plan, current)
                    or not allowed(SimpleNamespace(guild_id=plan['guild'], user=member), channel)):
                return
            if hasattr(self, 'match_button'):
                self.remove_item(self.match_button)
            self.room_buttons(current)
            content = '🎧 **語音已開局**\n' + roster_summary(current, True)
            embeds, page, last = roster_page(private.guild, current)
            if last:
                pages = RosterPages(self.cog, current, current['owner'], page, last)
                roster = discord.ui.Button(label='查看完整名單', row=1)
                roster.callback = lambda i: pages.turn(i, 0, new_reply=True)
                self.add_item(roster)
            await private.edit(content=content, embeds=[] if last else embeds, view=self, allowed_mentions=NONE)
        except (AccessError, discord.HTTPException, discord.RateLimited, OSError):
            # A dismissed private reply must never fall back to a channel post.
            log.info('Private room controls unavailable for plan %s', self.key)

    async def check_rescue(self, interaction, plan):
        from features.menu_actions import is_private_component
        if (self.rescue and self.rescue.current(plan, interaction, self.cog.book.clock())
                and is_private_component(interaction) and can_read(interaction) and allowed(interaction)):
            return True
        await interaction.response.send_message(private_copy(interaction.user, RESCUE_STALE),
                                                ephemeral=True, allowed_mentions=NONE)
        return False

    async def match(self, interaction):
        from features.tonight_matching_ui import open_matching
        if await self.check_rescue(interaction, self.cog.book.get(self.key)):
            if self.positions:
                if not self.positions.accepts(interaction) or self.positions.lock.locked():
                    await interaction.response.send_message('請等名單更新後再開啟配對。', ephemeral=True,
                                                            allowed_mentions=NONE)
                    return
                # Retire the old menu before yielding to the in-place navigation.
                self.stop()
                self.positions.remove()
            if hasattr(self, 'private_reply'):
                self.cog.room_panels.discard(self)
                self.private_reply = None
            await open_matching(self.cog, interaction)

    async def interaction_check(self, interaction):
        p = self.cog.book.get(self.key)
        if self.on_time and (interaction.data or {}).get('custom_id') == self.on_time.custom_id:
            return self.on_time.accepts(interaction)
        if self.positions and self.positions.handles(interaction):
            return bool(self.positions.accepts(interaction))
        if self.initial and not self.current_panel(p):
            await interaction.response.send_message('本局已變更，請重新確認房控。', ephemeral=True)
            return False
        if self.community_staff and (interaction.data or {}).get('custom_id') == self.community.custom_id:
            return True  # The callback fetches current roles, original card and room again.
        return bool(allowed(interaction) and p and p['channel'] == interaction.channel_id
                    and (p['owner'] == interaction.user.id or is_server_admin(interaction.user)))

    async def open_live(self, interaction, kind):
        from features.plan_live import LiveForm
        p = self.cog.book.get(self.key)
        if (not same_room(self.bound, p) or p['owner'] != interaction.user.id
                or p['channel'] != interaction.channel_id or p['guild'] != interaction.guild_id
                or not interaction.message.flags.ephemeral):
            await interaction.response.send_message('本局已變更，請從原卡重新開啟房控。', ephemeral=True)
            return
        self.bound = p
        await interaction.response.send_modal(wording_modal(interaction.user, LiveForm(self.cog, p, kind)))

    @discord.ui.button(label='修改時間／模式／人數')
    async def edit(self, interaction, button):
        p = self.cog.book.get(self.key)
        if self.rescue and not await self.check_rescue(interaction, p):
            return
        if not p or p['owner'] != interaction.user.id:
            await interaction.response.send_message('只有發起人可以修改。', ephemeral=True)
            return
        if self.bound or linked(p):
            await self.open_live(interaction, 'details')
            return
        await interaction.response.send_modal(wording_modal(interaction.user, PlanForm(
            self.cog, interaction.channel, p, rescue=self.rescue)))

    @discord.ui.button(label='選擇／移除公會', row=1)
    async def community(self, interaction, button):
        await edit_plan_community(self.cog, interaction, self.key)

    @discord.ui.button(label='開局／連接語音', style=discord.ButtonStyle.primary)
    async def start(self, interaction, button):
        p = self.cog.book.get(self.key)
        if not p or p['owner'] != interaction.user.id or p['status'] not in {'open', 'due', 'gathering'}:
            await interaction.response.send_message('只有發起人可為尚未開始的約局開局。', ephemeral=True)
            return
        await interaction.response.send_message('🎧 **開局確認**\n將使用本遊戲的小隊語音房；不會移動其他成員。\n原卡會提供加入入口；實際有人加入後，才提醒已同意的成員。',
            view=StartView(self.cog, self.key, interaction.user.id), ephemeral=True, allowed_mentions=NONE)

    @discord.ui.button(label='取消約局', style=discord.ButtonStyle.danger)
    async def cancel(self, interaction, button):
        from features.menu_actions import is_private_component
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.cog.lock:
            p = self.cog.book.get(self.key)
            valid = (self.current_panel(p) and not button.disabled and is_private_component(interaction)
                     and p['channel'] == interaction.channel_id and p['guild'] == interaction.guild_id
                     and p['status'] in {'open', 'due', 'gathering'} and not p.get('voice_attempt')
                     and allowed(interaction)
                     and (p['owner'] == interaction.user.id or is_server_admin(interaction.user)))
        if not valid:
            await interaction.followup.send(private_copy(interaction.user, CANCEL_STALE),
                                            ephemeral=True, allowed_mentions=NONE)
            return
        view = CancelPlanView(self.cog, p, interaction.user.id)
        game = discord.utils.escape_mentions(discord.utils.escape_markdown(p['game']))
        reply = await interaction.followup.send(
            private_copy(interaction.user, CANCEL_PROMPT).format(game=game, start=p['start']),
            view=view, ephemeral=True, wait=True, allowed_mentions=NONE)
        view.message_id = reply.id

    @discord.ui.button(label='活動／報名提醒', row=1)
    async def delivery(self, interaction, button):
        from features.plan_delivery_ui import Settings
        p = self.cog.book.get(self.key)
        if not p:
            await interaction.response.send_message('約局已無法使用。', ephemeral=True); return
        view = Settings(self.cog, p, interaction.user)
        if not await view.interaction_check(interaction):
            return
        await interaction.response.send_message(view.summary(p), view=view, ephemeral=True, allowed_mentions=NONE)


class CancelPlanView(SafeView):
    """A single decision on one private message and one version of the public card."""

    def __init__(self, cog, plan, actor):
        super().__init__(timeout=60)
        self.cog, self.actor = cog, actor
        self.message_id = None
        self.expires = asyncio.get_running_loop().time() + self.timeout
        self.expected = {k: plan.get(k) for k in (
            'id', 'guild', 'channel', 'message', 'owner', 'game', 'mode', 'start',
            'revision', 'status', 'voice', 'session')}
        self.generation = (plan.get('assembly') or {}).get('generation')
        # Only the newest prompt for this actor and plan can commit, even across menus.
        self.prompt_key = (actor, plan['id'])
        cog.cancel_prompts[self.prompt_key] = self

    def accepts(self, interaction):
        from features.menu_actions import is_private_component
        return (not self.is_finished() and asyncio.get_running_loop().time() < self.expires
                and self.cog.cancel_prompts.get(self.prompt_key) is self
                and interaction.user.id == self.actor and interaction.guild_id == self.expected['guild']
                and interaction.channel_id == self.expected['channel'] and is_private_component(interaction)
                and self.message_id is not None and interaction.message.id == self.message_id)

    def current(self):
        plan = self.cog.book.get(self.expected['id'])
        return (plan and plan['status'] in {'open', 'due', 'gathering'} and not plan.get('voice_attempt')
                and all(plan.get(k) == v for k, v in self.expected.items())
                and (plan.get('assembly') or {}).get('generation') == self.generation)

    async def authority(self, interaction):
        from features.plan_services import AccessError, fresh_source
        if not self.current() or not allowed(interaction):
            raise AccessError('stale')
        original = await interaction.channel.fetch_message(self.expected['message'])
        if (original.author.id != self.cog.bot.user.id or original.id != self.expected['message']
                or original.channel.id != self.expected['channel']):
            raise AccessError('source_mismatch')
        member, channel = await fresh_source(interaction.guild, self.actor, self.expected['channel'])
        admin = is_server_admin(member) and is_server_admin(interaction.user)
        fresh = SimpleNamespace(guild_id=interaction.guild_id, user=member, channel=channel)
        if (member.id != self.actor or member.pending or channel.id != self.expected['channel']
                or not allowed(fresh) or (self.actor != self.expected['owner'] and not admin)):
            raise AccessError('denied')
        return admin

    @discord.ui.button(label='確認取消約局', style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        from features.plan_services import AccessError
        if not self.accepts(interaction):
            await interaction.response.send_message(private_copy(interaction.user, CANCEL_INVALID),
                                                    ephemeral=True, allowed_mentions=NONE)
            return
        await interaction.response.defer()
        async with self.cog.lock:
            if self.is_finished():
                return
            try:
                admin = await self.authority(interaction)
            except (AccessError, discord.HTTPException, discord.RateLimited, OSError):
                admin = None
            # A keep click or timeout can win while fetching the card and permissions.
            if self.is_finished():
                return
            result = CANCEL_STALE
            plan = None
            with self.cog.book.lock:
                valid = admin is not None and self.accepts(interaction) and self.current()
                self.stop()
                if valid:
                    try:
                        plan = self.cog.book.act(self.expected['id'], self.actor, 'cancel', admin=admin)
                    except ValueError as exc:
                        result = str(exc)
            if plan:
                updated = await self.cog.refresh(plan)
                result = '已取消約局。' if updated else '已取消約局，原卡暫時未能更新。'
        await interaction.edit_original_response(content=private_copy(interaction.user, result),
                                                 view=None, allowed_mentions=NONE)

    @discord.ui.button(label='保留約局', style=discord.ButtonStyle.secondary)
    async def keep(self, interaction, button):
        if not self.accepts(interaction):
            await interaction.response.send_message(private_copy(interaction.user, CANCEL_INVALID),
                                                    ephemeral=True, allowed_mentions=NONE)
            return
        self.stop()
        result = '已保留約局。' if self.current() else CANCEL_INVALID
        await interaction.response.edit_message(content=private_copy(interaction.user, result),
                                                view=None, allowed_mentions=NONE)


class PlanEntry(SafeView):
    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        self.add_item(MainMenuButton())

    @discord.ui.button(label='📅 約一局', style=discord.ButtonStyle.primary, custom_id='plan:new:v1')
    async def create(self, interaction, button):
        await self.cog.menu_entry(interaction)


async def prepare_plan_voice(cog, interaction, p):
    """Called under the plan lock after the owner and source have been checked."""
    key, owner = p['id'], interaction.user.id
    if (owner != p['owner'] or p['status'] not in {'open', 'due', 'gathering', 'live'}
            or cog.book.clock() > deadline(p)):
        raise ValueError('此約局已無法開局，請重新開啟原卡。')
    room_id = p.get('voice')
    from features.central_voice import can_join, entry_game, requires_binding
    from features.central_layout import layout_for
    from features.lounge_voice import binding
    lounge = binding(interaction.guild) if p['channel'] == config.PUBLIC_CHAT_CHANNEL_ID else None
    central = layout_for(interaction.guild) and (
        requires_binding(interaction.channel) or requires_binding(interaction.guild.get_channel(p['channel']))
        or (room_id and requires_binding(interaction.guild.get_channel(room_id))))
    if lounge:
        def require_route(room=None):
            from features.tempvc_storage import creator_id
            cards = cog.bot.get_cog('SquadCards')
            routes = route_table(cards.state.get('settings') or {}) if cards else {}
            if routes.get(str(lounge.category)) != config.PUBLIC_CHAT_CHANNEL_ID:
                raise ValueError('閒聊場次記錄未設定，請由管理員核對。')
            source = interaction.guild.get_channel(p['channel'])
            member = interaction.guild.get_member(owner)
            if (not lounge.chat_matches(source) or not lounge.chat_matches(interaction.channel)
                    or not lounge.allows(interaction.channel, member)
                    or (room is not None and (not lounge.room_matches(room) or creator_id(room.id) != owner
                                             or not can_join(room, member)))):
                raise ValueError('閒聊房或頻道已變更，請重新核對原卡。')
        require_route()
        if room_id:
            room = interaction.guild.get_channel(room_id)
            if not room or room.id != room_id:
                raise ValueError('目前無法核對本局語音。')
            require_route(room)
    elif central:
        cards = cog.bot.get_cog('SquadCards')
        def require_route(room=None):
            source = interaction.guild.get_channel(p['channel'])
            routes = route_table(cards.state.get('settings') or {}) if cards else {}
            game = central_destination(source, routes)
            member = interaction.guild.get_member(owner)
            if (not game or game.chat_id != p['channel'] or central_destination(interaction.channel, routes) != game
                    or entry_game(source, member) != game):
                raise ValueError('房間或組隊頻道已變更，請重新核對原卡。')
            if room is None:
                return
            current = interaction.guild.get_channel(room.id)
            if (not current or any(voice_destination(copy, routes) != game.chat_id or not can_join(copy, member)
                                   for copy in (current, room))):
                raise ValueError('房間或組隊頻道已變更，請重新核對原卡。')
        require_route()
        if room_id:
            room = interaction.guild.get_channel(room_id)
            if not room or room.id != room_id:
                raise ValueError('目前無法核對本局語音。')
            require_route(room)
    if not room_id:
        if p.get('assembly', {}).get('opened'):
            raise ValueError('之前的集合已結束，請重新約一局。')
        if p['status'] == 'live':
            raise ValueError('目前無法核對本局語音。')
        tempvc = cog.bot.get_cog('TempVC')
        if tempvc is None:
            raise ValueError('語音功能暫時未能使用，約局紀錄仍保留。')
        cards = cog.bot.get_cog('SquadCards')
        settings = cards.state.get('settings', {}) if cards else {}
        routes = dict(settings.get('routes', {}))
        if 'category' in settings:
            routes.setdefault(str(settings['category']), settings['destination'])
        if not lounge and not central and str(getattr(interaction.channel, 'category_id', None)) not in routes:
            raise ValueError('此遊戲區尚未設定場次記錄，請由管理員核對；現有約局保留。')
        def begin_attempt():
            if lounge:
                require_route()
            cog.book.begin_voice_attempt(key, owner)
        room = await tempvc.room_for_plan(interaction, before_create=begin_attempt)
        if lounge or central:
            require_route(room)
        session = cards.state.get('sessions', {}).get(str(room.id))
        if session and session.get('ended') is not None:
            raise ValueError('上一局仍在整理足跡，請稍後重新開局。')
        p = cog.book.link_voice(key, owner, room.id)
        update_room_panels(cog, p)
        room_id = room.id
    names_synced = await sync_community_rooms(cog, p)
    await cog.refresh(p)
    if lounge or central:
        require_route(room)
    url = f'https://discord.com/channels/{p["guild"]}/{room_id}'
    message = f'本局語音已備妥：[加入語音]({url})。'
    if not lounge:
        message += '有人加入後才開始記錄實際場次。'
    return message if names_synced else message + '\n公會房名仍待同步。'


class StartView(SafeView):
    def __init__(self, cog, key, owner):
        super().__init__(timeout=120)
        self.cog, self.key, self.owner = cog, key, owner
        self.generation = (cog.book.get(key) or {}).get('assembly', {}).get('generation')

    @discord.ui.button(label='確認開局', style=discord.ButtonStyle.primary)
    async def start(self, interaction, button):
        p = self.cog.book.get(self.key)
        if (interaction.user.id != self.owner or not p or p['owner'] != self.owner
                or p['guild'] != interaction.guild_id or p['channel'] != interaction.channel_id
                or not allowed(interaction)):
            await interaction.response.send_message('此開局面板已無法使用，請重新開啟原卡。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        from features.plan_services import AccessError
        async with self.cog.lock:
            try:
                p = self.cog.book.get(self.key)
                if self.generation is not None:
                    p = await authorize_assembly(self.cog, interaction, self.key, self.generation, 'private')
                content = await prepare_plan_voice(self.cog, interaction, p)
            except AccessError:
                content = '目前無法核對原卡或你的權限。'
            except ValueError as exc:
                content = str(exc)
        await interaction.followup.send(content, ephemeral=True, allowed_mentions=NONE)


class PlanMenu(SafeView):
    def __init__(self, cog, owner):
        super().__init__(timeout=180)
        self.cog, self.owner = cog, owner

    async def interaction_check(self, interaction):
        if interaction.user.id == self.owner and can_read(interaction):
            return True
        await interaction.response.send_message('請重新開啟自己的「約一局」選單。', ephemeral=True)
        return False

    @discord.ui.button(label='現在玩', style=discord.ButtonStyle.primary)
    async def now(self, interaction, button):
        await self.cog.choose_destination(interaction, instant=True)

    @discord.ui.button(label='約定時間')
    async def scheduled(self, interaction, button):
        await self.cog.choose_destination(interaction)

    @discord.ui.button(label='看看現有約局')
    async def discover(self, interaction, button):
        from features.plan_browse_ui import browse
        await browse(self.cog,interaction)

    @discord.ui.button(label='我的約局', row=1)
    async def mine(self, interaction, button):
        await self.cog.my_plans(interaction)

    @discord.ui.button(label='今晚有空', emoji='🌙', row=1)
    async def tonight(self, interaction, button):
        from features.plan_browse_ui import browse
        await browse(self.cog, interaction, tonight=True)

    @discord.ui.button(label='✨ 今晚玩什麼？', row=1)
    async def ideas(self, interaction, button):
        from features.plan_inspiration import inspire
        await inspire(self.cog, interaction)


class SquadPlans(commands.Cog):
    def __init__(self, bot):
        self.bot, self.lock = bot, asyncio.Lock()
        self.book = PlanBook(DATA_DIR / 'squad_plans.json')
        self.room_panels = WeakSet()
        self.cancel_prompts = WeakValueDictionary()
        from features.squad_chat_prompt import Prompts
        self.chat_prompts = Prompts()
        from features.plan_services import PersonalReminders
        self.personal_reminders_v1 = PersonalReminders(self)
        from features.plan_delivery import PlanDelivery
        self.delivery = PlanDelivery(self)
        from features.plan_assembly_delivery import AssemblyDelivery
        self.assembly_delivery = AssemblyDelivery(self)

    @commands.Cog.listener()
    async def on_message(self, message):
        await self.chat_prompts.receive(self, message)

    async def member_status(self, guild, user_id, key):
        """02 integration: freshly authorized, read-only and roster-free."""
        from types import SimpleNamespace
        from features.squad_plans import public_status
        p = self.book.get(key)
        if not p or guild.id != config.GUILD_ID or p['guild'] != guild.id:
            return None
        try:
            member = await guild.fetch_member(user_id)
            channel = await guild.fetch_channel(p['channel'])
        except discord.HTTPException:
            return None
        i = SimpleNamespace(guild_id=guild.id, user=member, channel=channel)
        if not can_read(i):
            return None
        result = public_status(p)
        active = p['status'] in ACTIVE
        writable = allowed(i)
        result['permissions'] = dict(read=True, join=writable and active,
            edit=writable and p['owner'] == user_id and p['status'] in {'open', 'due', 'gathering'},
            cancel=writable and (p['owner'] == user_id or is_server_admin(member)) and p['status'] in {'open', 'due', 'gathering'},
            reminder=writable and user_id in confirmed(p) and active)
        return result

    async def tonight_entry(self, interaction):
        from features.plan_browse_ui import browse, words
        if not can_read(interaction):
            await interaction.response.send_message(words(interaction,
                '請完成驗證，並在可查看的社群文字頻道使用。',
                '請先完成驗證，再喺你睇到嘅社群文字頻道使用。'), ephemeral=True)
            return
        # A persistent button may also live on an older shared message.
        await interaction.response.defer(ephemeral=True, thinking=True)
        await browse(self, interaction, tonight=True)

    async def menu_entry(self, interaction):
        if not can_read(interaction):
            await interaction.response.send_message('請完成驗證，並在可查看的社群文字頻道使用。', ephemeral=True)
            return
        from features.language_preferences import language
        view = PlanMenu(self, interaction.user.id)
        description = '「今晚有空」可找有空位的約局。想找同遊戲的玩家，可另外選「登記今晚有空」。初次參加可選「新手友善」。'
        if language(interaction.user) == 'hk':
            description = '「今晚有空」可以搵仲有位嘅局。想識玩同一隻遊戲嘅人，可以再揀「登記今晚有空」。第一次玩可以揀「新手友善」。'
            view.now.label, view.mine.label = '而家玩', '我嘅約局'
            view.ideas.label = '✨ 今晚玩咩好？'
        embed = discord.Embed(title='🎮 約一局', description=description, color=0x4087DE)
        avatar = getattr(getattr(interaction.guild.me, 'display_avatar', None), 'url', None)
        if avatar:
            embed.set_thumbnail(url=avatar)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True, allowed_mentions=NONE)

    async def choose_destination(self, interaction, *, instant=False):
        if not can_read(interaction):
            await interaction.response.send_message('請在可查看的社群文字頻道開啟自己的約局選單。', ephemeral=True)
            return
        if squad_channel(interaction.channel, self) and allowed(interaction):
            await open_creation(interaction, self, interaction.channel, instant=instant)
            return
        channels = [channel for channel in interaction.guild.text_channels
                    if squad_channel(channel, self) and allowed(interaction, channel)
                    and all(getattr(channel.permissions_for(interaction.guild.me), name)
                            for name in ('view_channel', 'send_messages', 'embed_links', 'read_message_history'))]
        if not channels:
            from features.plan_browse_ui import next_steps
            await next_steps(interaction)
            return
        frequent = []
        if not instant and len(channels) > 1:
            by_id = {channel.id: channel for channel in channels}
            eligible = {c.id for c in channels if can_read(interaction, c)}
            frequent = self.book.frequent_channels(interaction.guild_id, interaction.user.id, eligible)
            channels = [by_id[key] for key in frequent] + [c for c in channels if c.id not in frequent]
        await interaction.response.send_message('📅 選擇要發起約局的頻道：',
            view=PlanChannelView(self, interaction.user.id, channels[:125], instant=instant, frequent=frequent), ephemeral=True)

    async def my_plans(self, interaction):
        from features.plan_browse_ui import browse
        await browse(self,interaction,mine=True)

    async def cog_load(self):
        self.delivery.recover()
        self.bot.add_view(PlanEntry(self))
        for p in self.book.all():
            if p['message']:
                # Register existing button IDs during startup before the directory may be loaded.
                self.bot.add_view(PlanView(self, p, show_community=True), message_id=p['message'])
            notice = p.get('assembly', {}).get('due', {}).get('message')
            if notice:
                self.bot.add_view(AssemblyView(self, p), message_id=notice)
        from features.squad_interest_card import InterestView
        self.book.expire_interests()
        for row in self.book.interests(statuses={'open', 'converting'}):
            if row.get('message'):
                self.bot.add_view(InterestView(self, row), message_id=row['message'])
        self.tick.start()

    def cog_unload(self):
        self.tick.cancel()

    async def refresh(self, p):
        updated = await SquadPlans.refresh_card(self, p)
        assembly = p.get('assembly') or {}
        if assembly.get('retired') or assembly.get('due', {}).get('message'):
            await self.assembly_delivery.refresh(self.book.get(p['id']))
        return updated

    async def refresh_card(self, p):
        channel = self.bot.get_channel(p['channel'])
        if not p['message']:
            self.book.availability(p['id'],'unknown_result')
            return False
        try:
            if not channel:
                channel = await self.bot.fetch_channel(p['channel'])
            message = await channel.fetch_message(p['message'])
            if message.author.id != self.bot.user.id:
                return False
            kwargs = {}
            if p['status'] not in {'gathering', 'live'}:
                from features.voice_invites import content
                kwargs['content'] = content(getattr(message, 'content', ''), {}, ended=True)
            community = matching_community(self.bot, p.get('community_key'), p['game'])
            await message.edit(embed=card(p, channel.guild, community=community),
                               view=PlanView(self, p, show_community=community is not None),
                               allowed_mentions=NONE, **kwargs)
            self.book.availability(p['id'],'available')
            self.book.clean(p['id'], p.get('revision', 0))
            return True
        except discord.NotFound:
            self.book.availability(p['id'],'card_deleted')
            return False
        except discord.Forbidden:
            self.book.availability(p['id'],'denied')
            return False
        except (OSError, asyncio.TimeoutError, discord.RateLimited):
            # Re-editing a known message is safe even if Discord accepted the first edit.
            self.book.availability(p['id'], 'temporary_failure' if p.get('assembly') else 'unknown_result')
            return False
        except discord.HTTPException:
            self.book.availability(p['id'],'temporary_failure')
            log.exception('Scheduled squad card refresh failed: %s', p['id'])
            return False

    @tasks.loop(seconds=30)
    async def tick(self):
        if not self.bot.is_ready():
            return
        try:
            async with self.lock:
                self.book.expire()
                from features.squad_interest_card import refresh_interest
                self.book.expire_interests()
                for row in self.book.interests(dirty_only=True):
                    await refresh_interest(self, row)
                for p in self.book.all():
                    if p.get('community_rooms_pending'):
                        await sync_community_rooms(self, p)
                    if p['status'] == 'gathering' and not self.bot.get_channel(p.get('voice')):
                        missing = True
                        if p.get('assembly'):
                            # A cold gateway cache is not evidence that the linked room was deleted.
                            try:
                                await self.bot.fetch_channel(p['voice'])
                                missing = False
                            except discord.NotFound:
                                pass
                            except (discord.HTTPException, discord.RateLimited, OSError):
                                missing = False
                        if missing:
                            self.book.release_voice(p['id'])
                        p = self.book.get(p['id'])
                    if p.get('delivery'):
                        await self.delivery.reconcile_event(p)
                        await self.delivery.flush_notices(self.book.get(p['id']))
                        p = self.book.get(p['id'])
                    if p.get('assembly'):
                        try:
                            await self.assembly_delivery.tick(p)
                        except Exception:
                            log.exception('Assembly reconciliation failed for plan %s', p['id'])
                        p = self.book.get(p['id'])
                    if p['dirty']:
                        await self.refresh(p)
        except Exception:
            log.exception('Scheduled squad reconciliation failed')

    @tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()

    @app_commands.command(name='約局', description='約定時間玩遊戲：填時間、模式及已有幾人')
    @app_commands.guild_only()
    async def plan(self, interaction: discord.Interaction):
        await self.menu_entry(interaction)

    @app_commands.command(name='約局面板', description='管理員：喺目前文字頻道放置約局按鈕')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.check(lambda i: is_server_admin(i.user))
    async def panel(self, interaction: discord.Interaction):
        if not allowed(interaction) or not is_server_admin(interaction.user):
            await interaction.response.send_message('只有管理員可設定入口。', ephemeral=True)
            return
        await interaction.response.send_message(PANEL_COPY,
            view=PlanEntry(self), allowed_mentions=NONE)

    @app_commands.command(name='約局整理', description='管理員：更新現有約局卡及已置頂入口；不新增通知')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def refresh_cards(self, interaction: discord.Interaction):
        if interaction.guild_id != config.GUILD_ID or not is_server_admin(await interaction.guild.fetch_member(interaction.user.id)):
            await interaction.response.send_message('只限本社群管理員。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        updated, failed = 0, 0
        async with self.lock:
            self.book.expire()
            for plan in self.book.all():
                if plan['guild'] == interaction.guild_id and plan['message']:
                    if await self.refresh(plan):
                        updated += 1
                    else:
                        failed += 1
            seen = set()
            async def update_entry(message):
                nonlocal updated
                if message.id in seen:
                    return
                seen.add(message.id)
                ids = {getattr(item, 'custom_id', None) for row in message.components for item in row.children}
                if message.author.id == self.bot.user.id and 'plan:new:v1' in ids:
                    await message.edit(content=PANEL_COPY, view=PlanEntry(self), allowed_mentions=NONE)
                    updated += 1
            for channel in interaction.guild.text_channels:
                if not squad_channel(channel, self):
                    continue
                try:
                    async for message in channel.pins():
                        await update_entry(message)
                    async for message in channel.history(limit=50):
                        await update_entry(message)
                except discord.HTTPException:
                    failed += 1
        await interaction.followup.send(f'已更新 {updated} 張現有卡片／入口；未完成 {failed} 項。沒有新增通知。', ephemeral=True)


async def setup(bot):
    await bot.add_cog(SquadPlans(bot), guild=TARGET)
