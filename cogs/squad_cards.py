"""Voice recruitment cards. Configure with /squad_setup; first-arrival user ping only."""
from __future__ import annotations
from features.wording import text as wording_text, view_copy as wording_view, modal_copy as wording_modal

import asyncio
from copy import copy, deepcopy
from contextlib import AsyncExitStack
import logging
import os
import re
import sqlite3
import time
import uuid

import discord
from discord import app_commands
from discord.ext import commands, tasks

import config
from core.json_storage import atomic_write_json, load_json_object
from core.permissions import is_admin_or_helper, is_server_admin, is_verified_member
from core.action_guard import shared_async_lock
from core.storage_paths import DATA_DIR
from core.safe_send import send_or_followup
from core.ui import SafeView
from core.card_navigation import MainMenuButton, MainMenuView
from features import game_id_reunion, squad_interest, squad_participants, voice_invites, voice_invite_trial as invite_trial
from features.card_art import banner_file
from features.central_layout import layout_for
from features.game_routing import route_table, voice_destination
from features.squad_game_chat import reserved_channel
from features.community_game import canonical_game, same_game
from features.menu_stats import run_stats

log = logging.getLogger(__name__)
TARGET = discord.Object(id=config.GUILD_ID)


def humans(channel):
    return [m for m in channel.members if not m.bot]


def sync_mode_name(cog, channel, session):
    if session.get('community_key'):
        return
    tempvc = cog.bot.get_cog("TempVC")
    if tempvc is not None:
        tempvc.queue_mode_name(channel, session.get("mode", ""))


# Shared labels are kept separate from version-specific options.
from core import squad_modes

GAME_LABELS = squad_modes.GAME_LABELS
MODE_PRESETS = squad_modes.MODE_PRESETS


def game_profile(channel, session):
    return squad_modes.voice_profile(channel, session)


def room_game(channel, session):
    """Room category or explicit recruitment choice only. Never infer from a room name."""
    category = squad_modes.category_voice_game(channel, session)
    label = getattr(getattr(channel, 'category', None), 'name', None)
    # Treat a server's decorative prefix separately from its exact game label.
    exact = canonical_game(re.sub(r'^[^\w]+', '', label)) if isinstance(label, str) else None
    if reserved_channel(channel):
        if not category:
            return ''
        exact = category
    if category and not same_game(category, exact):
        return ''  # The existing category hint can be broader than an exact title (e.g. GTA VI).
    game = session.get('game')
    if category and game and not same_game(category, game):
        return ''  # Conflicting sources must be resolved before selecting a community.
    return category or game or GAME_LABELS.get(session.get('profile'), '')


def conflicts_with_community(channel, session, game):
    # Ordinary participants may edit the game but cannot remove the owner's link.
    previous = session.get('game') or room_game(channel, session)
    return session.get('community_key') and previous != game and not same_game(previous, game)


REMOVE_BEFORE_SWITCH = '本局已連結公會，請先由房主或有權限的管理員移除公會，再切換遊戲。'


class ModePicker(discord.ui.Select):
    def __init__(self, cog, key, session, profile):
        self.cog, self.key, self.session, self.profile = cog, key, session, profile
        self.context = squad_modes.recruitment_context(cog.bot.get_channel(int(key)), session)
        options = [discord.SelectOption(label="未定／唔填", value="__none__")]
        options += [discord.SelectOption(label=mode, value=mode,
                                        default=mode == session.get("mode"))
                    for mode in MODE_PRESETS.get(profile, squad_modes.PLAN_MODES.get(profile, ()))]
        options.append(discord.SelectOption(label="自訂模式", value="__custom__"))
        super().__init__(placeholder="玩咩模式？（選填）", options=options, row=1)

    async def callback(self, interaction):
        value = self.values[0]
        if value == "__custom__":
            # A modal must be the initial response: never wait for the render lock
            # before opening it. Details rechecks the session and actor on submit.
            session = self.cog.state["sessions"].get(self.key)
            channel = self.cog.bot.get_channel(int(self.key))
            if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
                await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限。"), ephemeral=True)
                return
            if (self.profile != game_profile(channel, session)
                    or self.context != squad_modes.recruitment_context(channel, session)):
                await interaction.response.send_message("遊戲設定已改，請重新開啟招募設定。", ephemeral=True)
                return
            await interaction.response.send_modal(wording_modal(interaction.user, Details(self.cog, self.key, session)))
            return

        # Rendering/reconciliation can hold this lock across Discord REST calls.
        # Acknowledge first, then validate the current state before any mutation.
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            session = self.cog.state["sessions"].get(self.key)
            channel = self.cog.bot.get_channel(int(self.key))
            if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限。"), ephemeral=True)
                return
            if (self.profile != game_profile(channel, session)
                    or self.context != squad_modes.recruitment_context(channel, session)):
                await interaction.followup.send("遊戲設定已改，請重新開啟招募設定。", ephemeral=True)
                return
            # Preserve this session's established notification scope before saving
            # a category-derived display name; never migrate subscriptions.
            if squad_modes.category_game(channel):
                if conflicts_with_community(channel, session, squad_modes.category_voice_game(channel, session)):
                    await interaction.followup.send(REMOVE_BEFORE_SWITCH, ephemeral=True)
                    return
                topic = interest_topic(channel, session)
                if topic:
                    session.setdefault("interest_topic", topic)
            if session.get("mode") != value:
                session.pop("recruit_rank", None)
            session["mode"] = "" if value == "__none__" else value
            if self.profile == "tft" and value == squad_modes.DOUBLE_UP:
                session["missing"] = 1
            if squad_modes.category_game(channel):
                session["game"] = squad_modes.category_voice_game(channel, session)
            sync_mode_name(self.cog, channel, session)
            if self.profile:
                session["profile"] = self.profile
            self.context = squad_modes.recruitment_context(channel, session)
            session["dirty"] = True
            self.cog.save()
            await self.cog.render(channel, session, manual_refresh=True)
        await interaction.followup.send("已更新遊戲模式。", ephemeral=True)


STALE_RECRUITMENT = '召集卡已變更，請從最新的召集卡重新開啟招募設定。'


def recruitment_source(session):
    return (session.get('id'), session.get('destination'), session.get('message'),
            session.get('community_key'), session.get('community_revision', 0))


def current_card(interaction, session, message_id):
    return (type(message_id) is int and message_id > 0 and message_id == session.get('message')
            and not session.get('missing_card') and session.get('ended') is None
            and getattr(interaction, 'guild_id', None) == config.GUILD_ID
            and type(session.get('destination')) is int and session['destination'] > 0
            and getattr(interaction, 'channel_id', None) == session['destination'])


class GamePicker(discord.ui.Select):
    def __init__(self, cog, key, session, profile):
        self.cog, self.key, self.session = cog, key, session
        options = [discord.SelectOption(label=label, value=value, default=profile == value)
                   for value, label in GAME_LABELS.items()]
        options.append(discord.SelectOption(label="其他遊戲／自訂", value="other"))
        super().__init__(placeholder="遊戲／版本（選填）", options=options, row=0)

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            session = self.cog.state["sessions"].get(self.key)
            channel = self.cog.bot.get_channel(int(self.key))
            if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限。"), ephemeral=True)
                return
            actor = getattr(self.view, 'community_actor', None)
            if actor is not None:
                from features.squad_community import private_source
                source = self.view.community_source
                private_id = getattr(getattr(interaction, 'message', None), 'id', None)
                if (not private_source(interaction, actor.id, private_id)
                        or not current_card(interaction, session, source[2])
                        or recruitment_source(session) != source):
                    await interaction.followup.send(STALE_RECRUITMENT, ephemeral=True)
                    return
            if squad_modes.category_game(channel):
                await interaction.followup.send("遊戲分類已確定，請重新開啟招募設定。", ephemeral=True)
                return
            profile = self.values[0]
            if conflicts_with_community(channel, session, GAME_LABELS.get(profile, "")):
                await interaction.followup.send(REMOVE_BEFORE_SWITCH, ephemeral=True)
                return
            session.pop("recruit_rank", None)
            if profile == "other":
                session["profile"] = "other"
                session["mode"] = ""
                session["game"] = ""
            else:
                session.update(profile=profile, game=GAME_LABELS[profile], mode="")
            sync_mode_name(self.cog, channel, session)
            session["dirty"] = True
            self.cog.save()
            await self.cog.render(channel, session, manual_refresh=True)
            stale = actor is not None and (
                self.cog.state["sessions"].get(self.key) is not session
                or not current_card(interaction, session, source[2]) or recruitment_source(session) != source)
            choices = None if stale else RecruitmentChoices(self.cog, self.key, session, actor=actor)
        if stale:
            await interaction.edit_original_response(content=STALE_RECRUITMENT, view=None)
            return
        await interaction.edit_original_response(
            content=wording_text(getattr(interaction, "user", None), "遊戲已更新，模式同人數都可以唔填。"),
            view=wording_view(interaction.user, choices))


class Details(discord.ui.Modal, title="組隊狀態"):
    game = discord.ui.TextInput(label="玩緊乜？（選填）", max_length=100, required=False)
    mode = discord.ui.TextInput(label="模式（選填／自訂）", max_length=100, required=False)
    missing = discord.ui.TextInput(label="仲缺幾人？（留空＝不限人數）", max_length=2, required=False)

    def __init__(self, cog, key, session):
        super().__init__()
        self.cog, self.key, self.session = cog, key, session
        channel = cog.bot.get_channel(int(key))
        self.context = squad_modes.recruitment_context(channel, session)
        self.category_game = squad_modes.category_game(channel)
        self.game.default = session.get("game", "")
        if self.category_game:
            self.remove_item(self.game)
        self.mode.default = session.get("mode", "")
        self.missing.default = "" if not session.get("missing") else str(session["missing"])

    async def on_submit(self, interaction):
        value = str(self.missing.value).strip()
        if value and (not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 99):
            await interaction.response.send_message("請填 1–99，或者留空代表不限人數。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            session = self.cog.state["sessions"].get(self.key)
            channel = self.cog.bot.get_channel(int(self.key))
            if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限（需為在場成員、Admin 或 Helper）。"), ephemeral=True)
                return
            if self.context != squad_modes.recruitment_context(channel, session):
                await interaction.followup.send("遊戲設定已改，請重新開啟招募設定。", ephemeral=True)
                return
            game = (squad_modes.category_voice_game(channel, session) if self.category_game
                    else str(self.game.value).strip())
            if game != session.get("game", "") and conflicts_with_community(channel, session, game):
                await interaction.followup.send(REMOVE_BEFORE_SWITCH, ephemeral=True)
                return
            if self.category_game:
                topic = interest_topic(channel, session)
                if topic:
                    session.setdefault("interest_topic", topic)
                session["profile"] = game_profile(channel, session)
            if game != session.get("game") or str(self.mode.value).strip() != session.get("mode"):
                session.pop("recruit_rank", None)
            session.update(game=game, mode=str(self.mode.value).strip(),
                           missing=int(value) if value else None)
            sync_mode_name(self.cog, channel, session)
            session["dirty"] = True
            self.cog.save()
            await self.cog.render(channel, session, manual_refresh=True)
        await interaction.followup.send("已更新組隊狀態。", ephemeral=True)


class RecruitmentChoices(discord.ui.View):
    def __init__(self, cog, key, session, *, actor=None):
        super().__init__(timeout=180)
        self.cog, self.key, self.session = cog, key, session
        self.community_actor = actor
        self.community_source = recruitment_source(session)
        profile = game_profile(cog.bot.get_channel(int(key)), session)
        if not squad_modes.category_game(cog.bot.get_channel(int(key))):
            self.add_item(GamePicker(cog, key, session, profile))
        self.add_item(ModePicker(cog, key, session, profile))
        for count in (1, 2, 3, None):
            button = discord.ui.Button(
                label=f"缺 {count} 人" if count else "不限人數",
                style=discord.ButtonStyle.primary, row=2)
            async def choose(interaction, value=count):
                await self.set_count(interaction, value)
            button.callback = choose
            self.add_item(button)
        button = discord.ui.Button(label="其他數量／自訂", style=discord.ButtonStyle.secondary, row=2)
        button.callback = self.details
        self.add_item(button)
        button = discord.ui.Button(label='公會（選填／清除）', row=3)
        button.callback = self.community
        self.add_item(button)
        if actor is not None and session.get('rank_host'):
            from features.voice_rank import add_button
            add_button(self, actor)
        from features.squad_card_fc import enabled, open_intent
        if enabled(cog.bot.get_channel(int(key)), session):
            button = discord.ui.Button(label='球會招募偏好 (Beta)', row=3)
            async def preferences(interaction):
                await open_intent(cog, key, session, interaction)
            button.callback = preferences
            self.add_item(button)

    async def community(self, interaction):
        if self.is_finished():
            await send_or_followup(interaction, content='請重新開啟招募設定。', ephemeral=True)
            return
        await self.cog.open_session_community(interaction, self.key, self.session,
                                              source=self.community_source, actor=self.community_actor)

    async def set_count(self, interaction, value):
        await interaction.response.defer(ephemeral=True)
        async with self.cog.lock:
            session = self.cog.state["sessions"].get(self.key)
            channel = self.cog.bot.get_channel(int(self.key))
            if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限。"), ephemeral=True)
                return
            session["missing"] = value
            session["dirty"] = True
            self.cog.save()
            await self.cog.render(channel, session, manual_refresh=True)
        await interaction.followup.send(
            f"已更新：缺 {value} 人。" if value else "已更新：不限人數，歡迎加入！",
            ephemeral=True)

    async def details(self, interaction):
        session = self.cog.state["sessions"].get(self.key)
        channel = self.cog.bot.get_channel(int(self.key))
        if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "呢場已結束，或者你冇修改權限。"), ephemeral=True)
            return
        await interaction.response.send_modal(wording_modal(interaction.user, Details(self.cog, self.key, session)))




def interest_topic(channel, session):
    # Legacy footprints may carry a mode-scoped topic; storage aliases retain
    # their old button IDs while new sessions always use game-only topics.
    if session.get("interest_topic"):
        return session["interest_topic"]
    if channel is None and session.get('last_interest_topic'):
        return session['last_interest_topic']
    return squad_interest.topic(config.GUILD_ID, squad_modes.voice_topic_game(channel, session))


INTEREST_FIELD = "🙋 下次叫埋"
RECURRING_FIELD = "🔔 每次都叫"


def interest_roster(guild, destination, ids):
    """Only expose current members who can see this card; mentions never ping."""
    result = []
    if guild is None or destination is None:
        return result
    for uid in ids:
        member = guild.get_member(uid)
        if member and not member.bot and destination.permissions_for(member).view_channel:
            result.append((uid, discord.utils.escape_mentions(
                discord.utils.escape_markdown(member.display_name))))
    return result


def interest_summary(roster):
    lines = []
    for uid, name in roster:
        line = f"<@{uid}>"
        if len("、".join(lines + [line])) > 900:
            break
        lines.append(line)
    if not lines:
        return "未有人登記。"
    suffix = f"\n另有 {len(roster) - len(lines)} 人，按「下次通知名單」。" if len(lines) < len(roster) else ""
    return "、".join(lines) + suffix


from features.private_roster_views import InterestRosterPages, ParticipantPages


def remove_public_interest_fields(embed):
    """Never require a subscriber lookup to remove legacy public fields."""
    for index in reversed(range(len(embed.fields))):
        if embed.fields[index].name.startswith((INTEREST_FIELD, RECURRING_FIELD, "🙋 下次想玩")):
            embed.remove_field(index)


def same_footprint(message, embed, view):
    """Discord assigns layout IDs, but custom IDs, labels, order and emoji must match."""
    if len(message.embeds) != 1 or message.embeds[0].to_dict() != embed.to_dict():
        return False
    rows = []
    for component in getattr(message, 'components', ()):
        if not isinstance(component, discord.ActionRow):
            return False
        row = component.to_dict()
        row.pop('id', None)
        for button in row['components']:
            button.pop('id', None)
        rows.append(row)
    return rows == view.to_components()


class FootprintView(SafeView):
    def __init__(self, cog, value, *, ended=True, legacy_menu=False):
        super().__init__(timeout=None)
        self.cog = cog
        self.guild_id = value['guild_id'] if value else config.GUILD_ID
        if value:
            self.lock = cog.lock if cog is not None else asyncio.Lock()
            self.topic = dict(value, label=value['label'].split(' · ', 1)[0])
            self.add_topic_buttons(value, ended=ended)
        button = MainMenuButton(row=1 if ended and value else 0)
        if legacy_menu:
            # Dispatch old footprint buttons after restart without rendering a
            # second menu button on new cards or requiring the old game/room.
            button.custom_id = f"squad-main-menu:{value['id']}" if value else "squad-main-menu"
        self.add_item(button)

    def add_topic_buttons(self, value, *, ended):
        if ended:
            button = discord.ui.Button(label='📅 再約一局', style=discord.ButtonStyle.primary,
                                       custom_id=f"squad-next-plan:{value['id']}", row=0)
            button.callback = self.create_next
            self.add_item(button)
        for kind, label, prefix in (("once", "🙋 下次通知我", "squad-interest"),
                                     ("always", "🔔 每次通知我", "squad-interest-always")):
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary,
                                       custom_id=f"{prefix}:{value['id']}", row=1 if ended else 0)
            async def choose(interaction, choice=kind):
                await self.toggle(interaction, choice)
            button.callback = choose
            self.add_item(button)
        button = discord.ui.Button(label='👥 本局參與者', custom_id=f"squad-participants:{value['id']}", row=0 if ended else 1)
        button.callback = self.show_participants
        self.add_item(button)
        if ended:
            for action, label, callback in (
                ('thanks', '💛 隊友讚賞', self.show_thanks),
                ('reunion', '🤝 今晚再玩？', self.show_reunion),
            ):
                button = discord.ui.Button(label=label, custom_id=f"squad-{action}:{value['id']}", row=0)
                button.callback = callback
                self.add_item(button)
        button = discord.ui.Button(label="🔔 下次通知名單", style=discord.ButtonStyle.secondary,
                                   custom_id=f"squad-interest-roster:{value['id']}", row=1)
        button.callback = self.show_roster
        self.add_item(button)

    def add_game_ids(self):
        button = discord.ui.Button(label='互加好友', emoji='🎫', custom_id=game_id_reunion.CONTROL, row=0)
        async def open_ids(interaction):
            await game_id_reunion.open_exchange(self.cog, interaction)
        button.callback = open_ids
        self.add_item(button)

    async def show_thanks(self, interaction):
        from features.squad_thanks import Thanks
        await interaction.response.defer(ephemeral=True, thinking=True)
        await Thanks(self.ticket_source(interaction)).render(interaction)

    async def show_reunion(self, interaction):
        from features.squad_reunion import Reunion
        from features.squad_plans import tonight_end
        await interaction.response.defer(ephemeral=True, thinking=True)
        await Reunion(self.ticket_source(interaction), tonight_end(time.time())).render(interaction)

    @staticmethod
    def ticket_source(interaction):
        from core.private_source import Source
        return Source(interaction.user.id, interaction.guild_id, interaction.channel_id, interaction.message.id)

    async def show_participants(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        pages = ParticipantPages(interaction)
        await pages.render(interaction)

    async def create_next(self, interaction):
        if not await self.permitted(interaction):
            return
        plans = interaction.client.get_cog('SquadPlans')
        if plans is None:
            await interaction.response.send_message('預約功能暫時未能使用，請稍後再試。', ephemeral=True)
            return
        from cogs.squad_plans import allowed, squad_channel, PlanForm
        if not squad_channel(interaction.channel, plans) or not allowed(interaction):
            await plans.menu_entry(interaction)
            return
        form = PlanForm(plans, interaction.channel)
        form.game.default = self.topic['label']
        # The card carries this session's mode; subscriptions remain game-scoped.
        for embed in getattr(interaction.message, 'embeds', []):
            first_line = (embed.description or '').split('\n', 1)[0]
            prefix = '🎮 ' + discord.utils.escape_markdown(self.topic['label']) + ' · '
            if first_line.startswith(prefix):
                form.mode.default = first_line[len(prefix):][:80]
                break
        await interaction.response.send_modal(wording_modal(interaction.user, form))

    async def permitted(self, interaction):
        if interaction.guild_id != self.guild_id or interaction.user.bot:
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "請喺原本伺服器使用。"), ephemeral=True)
            return False
        if not interaction.permissions.view_channel:
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "你未有查看呢個頻道嘅權限。"), ephemeral=True)
            return False
        return True

    def source_session(self, message_id):
        if self.cog is not None:
            for session in self.cog.state["sessions"].values():
                if session.get("message") == message_id:
                    return session['id']
        return squad_interest.card_session(message_id)

    async def refresh(self, interaction, *, source_message=None):
        source_message = source_message if source_message is not None else interaction.message
        await run_stats(squad_interest.track_card, self.topic['id'], interaction.channel_id,
                        source_message.id, self.source_session(source_message.id))
        if self.cog is not None:
            await self.cog.refresh_interest_cards(self.topic)
        else:
            message = await interaction.channel.fetch_message(source_message.id)
            if message.author.id != interaction.client.user.id or not message.embeds:
                raise ValueError("Not a bot card")
            embed = message.embeds[0].copy()
            legacy = squad_participants.compact_legacy(embed)
            if legacy:
                await run_stats(squad_participants.preserve_legacy, message.id, self.topic['guild_id'], interaction.channel_id, legacy)
            remove_public_interest_fields(embed)
            await message.edit(embed=embed, view=self, allowed_mentions=discord.AllowedMentions.none())

    async def show_roster(self, interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        pages = InterestRosterPages(interaction.user.id, [], self.topic['label'],
                                    source_view=self, source_message=interaction.message)
        await pages.render(interaction)

    async def toggle(self, interaction, kind='once', *, source_message=None, roster_pages=None):
        if not await self.permitted(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=roster_pages is None)
        source_message = source_message if source_message is not None else interaction.message
        async with self.lock:
            consent_scope=await run_stats(squad_interest.canonical_scope,self.topic['id'])
            async with shared_async_lock('subscription-consent',interaction.guild_id,consent_scope):
                if roster_pages is not None:
                    from core.private_source import SourceUnavailable
                    try:
                        _, _, source_message = await roster_pages.source.resolve(interaction)
                    except SourceUnavailable:
                        from features.notification_words import text as private_text
                        await interaction.edit_original_response(content=private_text(interaction.user, 'denied'),embed=None,view=None)
                        return
                joined = await run_stats(squad_interest.toggle, self.topic['id'], interaction.guild_id,
                                         interaction.user.id, kind, self.source_session(source_message.id))
            refreshed = True
            try:
                await self.refresh(interaction, source_message=source_message)
            except (discord.HTTPException, ValueError):
                refreshed = False
                log.exception("Card roster refresh failed: message=%s", interaction.message.id)
        label = discord.utils.escape_mentions(discord.utils.escape_markdown(self.topic['label']))
        if not joined:
            text = f"已取消 **{label}** 開局通知。"
        elif kind == 'once':
            text = '{0}{1}{2}'.format(wording_text(getattr(interaction, 'user', None), '🙋 記低咗，下次 **'), label, wording_text(getattr(interaction, 'user', None), '** 開局叫埋你！只通知下一局；再撳就取消。'))
        else:
            text = '{0}{1}{2}'.format(wording_text(getattr(interaction, 'user', None), '🔔 記低咗，以後每次 **'), label, wording_text(getattr(interaction, 'user', None), '** 開局都叫你！再撳就取消。'))
        if not refreshed:
            text += '\n登記已儲存；卡片暫時未更新，可按「下次通知名單」重試。'
        if roster_pages is not None:
            await roster_pages.render(interaction, replace=True, content=text)
        else:
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class CardView(FootprintView):
    def __init__(self, cog, key, session, *, show_community=None):
        value = interest_topic(cog.bot.get_channel(int(key)), session)
        # A room category normally supplies the game; unknown games still get
        # join/settings controls without creating a notification subscription.
        super().__init__(cog, value, ended=False)
        self.cog, self.key, self.session = cog, key, session
        interests = list(self.children)
        self.clear_items()
        self.add_item(discord.ui.Button(label="🎮 加入語音", style=discord.ButtonStyle.link,
            url=f"https://discord.com/channels/{config.GUILD_ID}/{key}", row=0))
        for item in interests:
            item.row = 0 if item.custom_id.startswith('squad-participants:') else 1
            self.add_item(item)
        button = discord.ui.Button(label="⚙️ 招募設定", style=discord.ButtonStyle.secondary,
                                   custom_id=f"squad:{session['id']}", row=0)
        button.callback = self.edit
        self.add_item(button)
        exchange = discord.ui.Button(label='互加好友', style=discord.ButtonStyle.secondary,
                                     custom_id=f"squad-game-ids:{session['id']}", row=2)
        async def open_game_ids(interaction):
            from features.game_id_ui import open_exchange
            await open_exchange(cog, key, session, interaction)
        exchange.callback = open_game_ids
        self.add_item(exchange)
        from features.game_id_ui import add_id_shortcut
        add_id_shortcut(self, cog.bot.get_channel(int(key)), session)
        from features.squad_notify_confirm import requires_confirmation, open_confirmation
        if requires_confirmation(cog.bot.get_channel(int(key)), session):
            notify = discord.ui.Button(label='📣 通知隊友', style=discord.ButtonStyle.primary,
                                       custom_id=f"squad-notify:{session['id']}", row=2)
            async def preview(interaction):
                await open_confirmation(cog, key, session, interaction)
            notify.callback = preview
            self.add_item(notify)
        if session.get('community_key') and show_community is None:
            from features.squad_community import matching_community
            game = room_game(cog.bot.get_channel(int(key)), session)
            show_community = matching_community(cog.bot, session['community_key'], game)
        if session.get('community_key') and show_community:
            from features.squad_community import add_community_details
            add_community_details(self, cog.bot, session['community_key'],
                                  custom_id=f"squad-community:{session['id']}", row=2)

    async def edit(self, interaction):
        session = self.cog.state["sessions"].get(self.key)
        channel = self.cog.bot.get_channel(int(self.key))
        if session is not self.session or session.get("ended") is not None or not channel or (not is_admin_or_helper(interaction.user) and interaction.user not in humans(channel)):
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "只限呢個 call 嘅在場成員、Admin 或 Helper 修改。"), ephemeral=True)
            return
        # A view can be constructed before Discord assigns its public message ID.
        # Bind to the card actually clicked, never a later session message.
        message = getattr(interaction, 'message', None)
        if (not current_card(interaction, session, getattr(message, 'id', None))
                or getattr(getattr(message, 'flags', None), 'ephemeral', None) is not False):
            await interaction.response.send_message(STALE_RECRUITMENT, ephemeral=True)
            return
        await interaction.response.send_message(
            wording_text(getattr(interaction, "user", None), "揀遊戲模式或快捷人數；全部選填，唔填都歡迎加入。"),
            view=wording_view(interaction.user, RecruitmentChoices(self.cog, self.key, session, actor=interaction.user)), ephemeral=True)


class SessionNoticeView(FootprintView):
    def __init__(self, cog, value, voice_id):
        super().__init__(cog, value, ended=False)
        self.add_item(discord.ui.Button(label="🎮 加入語音", style=discord.ButtonStyle.link,
            url=f"https://discord.com/channels/{value['guild_id']}/{voice_id}"))


class SquadCards(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.path = os.getenv("SQUAD_CARDS_PATH", str(DATA_DIR / "squad_cards.json"))
        self.state = load_json_object(self.path, lambda: {"settings": {}, "sessions": {}})
        self.interest_baseline = {s["id"] for s in self.state["sessions"].values() if s.get("id")}
        self.lock = asyncio.Lock()
        self.arrivals = {}
        self.last_error = None
        for key, session in self.state["sessions"].items():
            if session.get("message") and not session.get('plan_id'):
                # Register existing button IDs without requiring the live room cache during startup.
                bot.add_view(CardView(self, key, session, show_community=True), message_id=session["message"])
        fallback = FootprintView(self, None, legacy_menu=True)
        if self.state.get('game_id_reunions'):
            fallback.add_game_ids()  # Also handles topicless footprints after restart.
        bot.add_view(fallback)
        for value in squad_interest.topics():
            bot.add_view(FootprintView(self, value, legacy_menu=True))
        self.tick.start()

    def save(self):
        atomic_write_json(self.path, self.state)

    async def community_room(self, interaction, key, expected, source, *, for_rank=False, require_directory=False):
        """Recheck both the recruitment source and the current room-control actor."""
        from cogs.tempvc import user_can_admin_teardown
        from features import tempvc_storage
        def current():
            session = self.state['sessions'].get(key)
            plans = self.bot.get_cog('SquadPlans')
            from features.squad_plans import PlanBook
            if isinstance(getattr(plans, 'book', None), PlanBook) and plans.book.for_voice(int(key)):
                return False
            return (session is expected and session.get('ended') is None
                    and not session.get('missing_card') and recruitment_source(session) == source
                    and not session.get('plan_id') and not session.get('voice_invite', {}).get('plan')
                    and interaction.guild_id == config.GUILD_ID
                    and interaction.channel_id == session.get('destination'))
        if not current() or interaction.guild is None or interaction.user.bot:
            return None
        tempvc = self.bot.get_cog('TempVC')
        if tempvc is None:
            return None
        try:
            channel = await interaction.guild.fetch_channel(int(key))
            if not isinstance(channel, discord.VoiceChannel) or channel.guild.id != config.GUILD_ID:
                return None
            destination = await interaction.guild.fetch_channel(source[1])
            if not isinstance(destination, discord.TextChannel) or destination.guild.id != config.GUILD_ID:
                return None
            if source[2]:
                message = await destination.fetch_message(source[2])
                if message.id != source[2] or message.author.id != self.bot.user.id:
                    return None
            member = copy(await interaction.guild.fetch_member(interaction.user.id))
            guild = copy(interaction.guild)
            guild._roles = {role.id: role for role in await interaction.guild.fetch_roles()}
            member.guild = guild
            channel.guild = guild
            destination.guild = guild
        except (discord.HTTPException, OSError):
            return None
        owner = tempvc_storage.creator_id(int(key))
        voice = getattr(getattr(member, 'voice', None), 'channel', None)
        from utils import is_temp_vc_id
        if (not current() or not isinstance(channel, discord.VoiceChannel)
                or channel.guild.id != config.GUILD_ID or not is_temp_vc_id(channel.id)
                or not owner or member.bot
                or not (is_admin_or_helper(member) or (
                    voice is not None and voice.id == channel.id
                    and (member.id == owner or user_can_admin_teardown(member))))):
            return None
        # This member snapshot is newer than the picker's directory authorization.
        if require_directory and not (is_admin_or_helper(member) or is_verified_member(member)):
            return None
        permissions = channel.permissions_for(member)
        destination_permissions = destination.permissions_for(member)
        if (not permissions.view_channel or not permissions.connect
                or not destination_permissions.view_channel or not destination_permissions.read_message_history):
            return None
        if for_rank:
            from types import SimpleNamespace
            from cogs.squad_plans import allowed
            if (member.id != owner or not voice or voice.id != channel.id
                    or not allowed(SimpleNamespace(guild_id=guild.id, user=member), destination)):
                return None
        return tempvc, channel, owner

    async def open_session_community(self, interaction, key, expected, *, source=None, actor=None):
        from features.squad_community import choose_community, matching_community, private_source
        from features.community_directory import DirectoryUnavailable
        source = source or recruitment_source(expected)
        game = room_game(self.bot.get_channel(int(key)), expected)

        def current():
            return (self.state['sessions'].get(key) is expected and recruitment_source(expected) == source
                    and room_game(self.bot.get_channel(int(key)), expected) == game)

        # The selector may perform REST authorization; acknowledge before locks/reads.
        if actor is not None:
            message_id = getattr(getattr(interaction, 'message', None), 'id', None)
            if interaction.response.is_done() or not private_source(interaction, actor.id, message_id):
                await send_or_followup(interaction, content='請從自己的召集卡重新開啟招募設定。', ephemeral=True)
                return
            await interaction.response.defer()
        else:
            # The separate picker has no navigation callback to check the room.
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True, thinking=True)
            async with self.lock:
                context = await self.community_room(interaction, key, expected, source)
            if context is None or room_game(context[1], expected) != game:
                await interaction.followup.send('只限原小隊房內的現行房主、獲授權房控管理者，或 Admin／Helper；約局請從原約局卡設定。', ephemeral=True)
                return

        async def settings(component, content):
            # Saving a community changes its revision, but never transfers ownership
            # of this private panel to a replacement public message.
            if (self.state['sessions'].get(key) is not expected
                    or not current_card(component, expected, source[2])
                    or recruitment_source(expected)[:3] != source[:3]):
                await component.edit_original_response(content=STALE_RECRUITMENT, embed=None,
                    view=None, allowed_mentions=discord.AllowedMentions.none())
                return
            view = RecruitmentChoices(self, key, expected, actor=component.user)
            await component.edit_original_response(content=content, embed=None,
                view=wording_view(component.user, view), allowed_mentions=discord.AllowedMentions.none())

        async def navigate(component, *, back=False):
            async with self.lock:
                context = await self.community_room(component, key, expected, source, require_directory=True)
                if context is None or room_game(context[1], expected) != game:
                    await component.followup.send('場次或權限已變更，請重新開啟招募設定。', ephemeral=True)
                    return False
            if back:
                await settings(component, wording_text(component.user, '揀遊戲模式或快捷人數；全部選填，唔填都歡迎加入。'))
            return True

        async def selected(component, community_key):
            async with self.lock:
                context = await self.community_room(component, key, expected, source,
                                                    require_directory=actor is not None)
                if context is None or not current() or room_game(context[1], expected) != game:
                    await component.followup.send('場次、原頻道或房控權限已變更，未更新公會。', ephemeral=True)
                    return
                try:
                    card = matching_community(self.bot, community_key, game, strict=True)
                except DirectoryUnavailable:
                    await component.followup.send('公會目錄暫時無法讀取，未更改設定。', ephemeral=True)
                    return
                if community_key and card is None:
                    await component.followup.send('此公會已不可選用，請重新開啟選單。', ephemeral=True)
                    return
                _, channel, owner = context
                previous = dict(expected)
                expected['community_key'] = community_key
                expected['community_owner'] = owner
                expected['community_revision'] = expected.get('community_revision', 0) + 1
                expected['dirty'] = True
                try:
                    self.save()
                except OSError:
                    expected.clear()
                    expected.update(previous)
                    await component.followup.send('設定未能儲存，未排入房名更新，請稍後再試。', ephemeral=True)
                    return
                await self.sync_community_room(channel, expected)
                await self.render(channel, expected, manual_refresh=True)
            if actor is None:
                await component.edit_original_response(content='已儲存公會設定；房名會按節流更新。', view=None)
                return
            from cogs.community_directory import safe_text
            result = f"已選擇公會「{safe_text(card['name'])}」。" if card else '已移除公會。'
            await settings(component, result + '房名可能稍後才會更新。')

        await choose_community(interaction, self.bot, selected, game=game, current_key=expected.get('community_key'),
                               is_current=current, on_navigate=navigate if actor is not None else None)

    async def sync_community_room(self, channel, session, *, clear=False):
        """Journal optional naming work without gating cards, notices or session end."""
        if not session.get('community_owner'):
            return True
        voice = channel.id if channel else next((int(key) for key, value in self.state['sessions'].items()
                                                 if value is session), None)
        if voice is None:
            return True
        source = f"session:{session['id']}"
        update = dict(voice=voice, owner=session['community_owner'],
                      key=None if clear else session.get('community_key'), clear=clear,
                      mode='' if clear else session.get('mode', ''))
        pending = self.state.setdefault('community_name_updates', {})
        if pending.get(source) != update:
            pending[source] = update
            getattr(self, '_community_retry_after', {}).pop(source, None)
            try:
                self.save()
            except OSError:
                # Keep the intent in memory; the core's next state save also persists it.
                log.exception('Could not persist optional room name intent: source=%s', source)
        return True

    async def retry_community_names(self):
        """Drain only naming intents; never refresh cards or send notifications here."""
        pending = self.state.get('community_name_updates', {})
        if not pending:
            return
        from features import tempvc_storage
        from features.community_directory import DirectoryUnavailable
        from features.squad_community import matching_community
        from features.squad_plans import PlanBook
        retries = getattr(self, '_community_retry_after', None)
        if retries is None:
            self._community_retry_after = retries = {}
        for source, update in list(pending.items()):
            if retries.get(source, 0) > time.time():
                continue
            retries[source] = time.time() + 15
            try:
                owner = tempvc_storage.creator_id(update['voice'])
                if owner == update['owner']:
                    tempvc = self.bot.get_cog('TempVC')
                    if tempvc is None:
                        continue
                    channel = self.bot.get_channel(update['voice'])
                    if channel is None:
                        try:
                            channel = await self.bot.fetch_channel(update['voice'])
                        except discord.NotFound:
                            channel = None
                    if channel is not None:
                        if (not isinstance(channel, discord.VoiceChannel) or channel.id != update['voice']
                                or channel.guild.id != config.GUILD_ID):
                            continue
                        session = self.state['sessions'].get(str(update['voice']))
                        plans = self.bot.get_cog('SquadPlans')
                        linked = isinstance(getattr(plans, 'book', None), PlanBook) and plans.book.for_voice(channel.id)
                        active = (not update['clear'] and session and source == f"session:{session['id']}"
                                  and session.get('ended') is None and not session.get('plan_id')
                                  and not session.get('voice_invite', {}).get('plan') and not linked
                                  and session.get('community_owner') == update['owner']
                                  and session.get('community_key') == update['key'])
                        card = (matching_community(self.bot, update['key'], room_game(channel, session), strict=True)
                                if active and update['key'] else None)
                        if pending.get(source) is not update:
                            continue
                        if not await tempvc.set_community_name(channel, card['name'] if card else None,
                                                              owner_id=owner, source=source,
                                                              mode=session.get('mode', '') if active else ''):
                            continue
                if pending.get(source) is update:
                    pending.pop(source)
                    try:
                        self.save()
                    except OSError:
                        pending[source] = update
                        raise
                    retries.pop(source, None)
            except (DirectoryUnavailable, sqlite3.Error, OSError, discord.HTTPException, TimeoutError):
                # Optional directory/storage/transport failure leaves the prior room name alone.
                log.warning('Optional community room name deferred: source=%s', source)

    def cog_unload(self):
        self.tick.cancel()
        task = getattr(self, '_community_retry_task', None)
        if task is not None:
            task.cancel()

    async def share_voice(self, interaction, voice_id):
        """Explicit opt-in; all sends/creates serialize with the lifecycle sweeper."""
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            channel = self.bot.get_channel(voice_id)
            settings = self.state['settings']
            routes = dict(settings.get('routes', {}))
            if 'category' in settings:
                routes.setdefault(str(settings['category']), settings['destination'])
            session = self.state['sessions'].get(str(voice_id))
            destination_id = (session.get('destination') if session else
                              voice_destination(channel, routes))
            plans = self.bot.get_cog('SquadPlans')
            linked = plans.book.for_voice(voice_id) if plans else None
            if linked and linked['status'] in {'gathering', 'live'}:
                original_plan = session and (session.get('plan_id') or session.get('voice_invite', {}).get('plan'))
                if original_plan and original_plan != linked['id']:
                    await interaction.followup.send('原約局連接已改變，未建立另一張招募卡。', ephemeral=True)
                    return
                destination_id = linked['channel']
            elif session and (session.get('plan_id') or session.get('voice_invite', {}).get('plan')):
                await interaction.followup.send('原約局已結束或解除連接，未建立新招募卡。', ephemeral=True)
                return
            if not channel or not destination_id or (session and session.get('ended') is not None):
                await interaction.followup.send('房間不存在、未設招募路線，或本局正在結束；未建立邀請。', ephemeral=True)
                return
            try:
                scope = invite_trial.require(self, channel, self.bot.get_channel(destination_id),
                                             interaction.user.id, guild_id=interaction.guild_id)
            except invite_trial.TrialDenied as exc:
                await interaction.followup.send(str(exc), ephemeral=True)
                return
            token = voice_invites.presence_token(self, voice_id)
            check = lambda: voice_invites.checkpoint(self, channel, session, token)
            try:
                await voice_invites.authorize(self.bot, interaction.guild_id, voice_id,
                                              destination_id, interaction.user.id, check=check,
                                              trial_cog=self, trial_revision=scope['revision'])
                check()
            except (voice_invites.ShareDenied, invite_trial.TrialDenied, discord.HTTPException, OSError, TimeoutError) as exc:
                text = str(exc) if isinstance(exc, (voice_invites.ShareDenied, invite_trial.TrialDenied)) else '暫時無法核實房間或權限，請稍後再試。'
                await interaction.followup.send(text, ephemeral=True)
                return
            now = time.time()
            if session is None:
                members = humans(channel)
                session = dict(id=uuid.uuid4().hex, started=now, qualified=now,
                    participants={str(m.id): m.display_name for m in members},
                    destination=destination_id, first_member=min(members, key=lambda m:
                        self.arrivals.get((channel.id, m.id), now)).id)
                from features.voice_rank import capture
                capture(channel, session)
                self.state['sessions'][str(voice_id)] = session
                if str(voice_id) in getattr(self, 'startup_occupied', set()):
                    self.interest_baseline.add(session['id'])
            self.__dict__.setdefault('_invite_presence_starts', {}).setdefault(voice_id, session.get('qualified') or now)
            invite = session.get('voice_invite')
            if invite and invite.get('scope_stopped'):
                await interaction.followup.send('本局分享已停止；請在下一個新場次再試，原卡及房控照常。', ephemeral=True)
                return
            if not invite or invite['state'] == 'denied' or (invite['state'] == 'rate_limited' and invite['retry_at'] <= now):
                session['voice_invite'] = dict(state='requested', requester=interaction.user.id,
                                               voice=voice_id, plan=linked['id'] if linked else None,
                                               trial_revision=scope['revision'])
            if not session.get('message'):
                session['share_waiting'] = True
            session['dirty'] = True
            self.save()
            try:
                await self.render(channel, session)
            except invite_trial.TrialDenied as exc:
                invite_trial.stop(self, session, str(exc))
                await invite_trial.withdraw(self, session)
            except voice_invites.PresenceChanged:
                pass  # Persisted intent waits for a new continuous presence window.
            except (discord.HTTPException, OSError, TimeoutError, RuntimeError):
                log.exception('Voice share incomplete: session=%s', session['id'])
            self.save()
            invite = session['voice_invite']
            text = f"招募目的地：<#{session['destination']}>。模式及缺額選填。"
            if not session.get('message'):
                qualified = session.get('qualified')
                if qualified is None or time.time() - qualified < 30:
                    text += '\n已儲存招募意圖；真人連續留滿30秒才出卡及按原有規則通知。'
                else:
                    text += '\n招募卡未確認發布；如發送結果待查，系統唔會盲目重發，請管理員核對。'
            else:
                text += f"\n[原招募卡](https://discord.com/channels/{interaction.guild_id}/{session['destination']}/{session['message']})"
            if session.get('missing_card'):
                text += '\n原招募卡已不存在或不可用；未另發新卡。'
            link = voice_invites.url(session)
            if link:
                text += '\n本局語音邀請（最多1小時）：' + link
            elif invite['state'] == 'uncertain':
                text += '\n建立邀請結果待核對；為免重複，唔會自動再建。'
            elif invite.get('error'):
                text += '\n' + invite['error']
                if invite['state'] == 'rate_limited':
                    text += f"（<t:{int(invite['retry_at'])}:R>）"
            elif invite['state'] in {'expired', 'revoked', 'revoking'}:
                text += '\n本局邀請已到期或正在撤銷；請使用原卡語音入口。'
            await interaction.followup.send(text,
                view=wording_view(interaction.user, RecruitmentChoices(self, str(voice_id), session)),
                ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def render(self, channel, session, ended=False, *, manual_refresh=False, existing_only=False):
        if session.get('fc_deleted_card') and session['fc_deleted_card'] == session.get('message'):
            return False
        if existing_only and not session.get('message'):
            return False
        session["dirty"] = True
        if not ended and session.get("voice_invite", {}).get("scope_stopped"):
            if not invite_trial.render_allowed(self, session, manual=manual_refresh):
                return False
        token = voice_invites.presence_token(self, channel.id) if channel and session.get('voice_invite') else None
        from features.squad_game_chat import reserved_channel
        central = reserved_channel(channel)
        def check():
            if central and not ended:
                current = self.bot.get_channel(channel.id)
                routes = route_table(self.state.get('settings') or {})
                if (current is not channel or not session.get('destination')
                        or voice_destination(current, routes) != session['destination']):
                    raise RuntimeError('Central game route changed')
            if not ended and token is not None:
                invite = session['voice_invite']
                if invite.get('state') == 'active' and not invite.get('scope_stopped'):
                    try:
                        invite_trial.require(self, self.bot.get_channel(channel.id), self.bot.get_channel(session['destination']),
                                             invite['requester'], revision=invite.get('trial_revision'))
                    except invite_trial.TrialDenied as exc:
                        invite_trial.stop(self, session, str(exc))
                        raise
                voice_invites.checkpoint(self, channel, session, token,
                    qualified=not session.get('message') or session.get('share_waiting', False))
        if central:
            check()
        async def checked(operation):
            try:
                result = await operation
            except (discord.HTTPException, OSError, TimeoutError) as exc:
                if not ended and session.get('voice_invite', {}).get('scope_stopped'):
                    invite_trial.render_failed(self, session, exc)
                raise
            check()
            return result
        if not ended and session.get('voice_invite'):
            voice_invites.sync_presence(self, channel, session)
        # The private pre-card settings UI must not bypass continuous presence.
        if not ended and (not session.get('message') or session.get('share_waiting')) and 'qualified' in session:
            if session['qualified'] is None or time.time() - session['qualified'] < 30:
                self.save()
                return
        from features.squad_plans import PlanBook
        plans = getattr(self.bot, 'get_cog', lambda _: None)('SquadPlans')
        if not isinstance(getattr(plans, 'book', None), PlanBook):
            plans = None
        bound_plan = session.get('plan_id') or session.get('voice_invite', {}).get('plan')
        plan = (plans.book.get(bound_plan) if bound_plan else plans.book.for_voice(channel.id) if channel else None) if plans else None
        if plan and channel and plan.get('voice') != channel.id:
            plan = None
        if plan and plan['status'] in {'gathering', 'live'}:
            if central and plan['channel'] != session.get('destination'):
                raise RuntimeError('Plan and room belong to different game chats')
            if session.get('community_owner'):
                await self.sync_community_room(channel, session, clear=True)
            if session.get('message') and session['message'] != plan['message']:
                old_destination = self.bot.get_channel(session['destination'])
                try:
                    old = await checked(old_destination.fetch_message(session['message']))
                    if old.author.id != self.bot.user.id:
                        raise RuntimeError('Linked squad card author mismatch')
                    url = f"https://discord.com/channels/{plan['guild']}/{plan['channel']}/{plan['message']}"
                    await checked(old.edit(content=f'本局已連接約局 · [前往原卡]({url})', embed=None, view=MainMenuView(),
                                   allowed_mentions=discord.AllowedMentions.none()))
                    await checked(run_stats(squad_interest.forget_card, old.id))
                except discord.NotFound:
                    pass
            if session.get('game') != plan['game']:
                session.pop('interest_topic', None)
                session.pop('last_interest_topic', None)
            session.update(plan_id=plan['id'], message=plan['message'], destination=plan['channel'],
                           game=plan['game'], mode=plan['mode'])
            if not ended:
                starting = plan['status'] == 'gathering'
                plan = plans.book.sync_session(plan['id'], plan['voice'], session['id'])
                if plan is None:
                    session['missing_card'] = True
                    self.save()
                    return
                if starting:
                    from cogs.squad_plans import update_room_panels
                    update_room_panels(plans, plan)
            self.save()
        elif bound_plan:
            # A cancelled or detached plan cannot keep sending its session notifications.
            session['missing_card'] = True
            if session.get('voice_invite'):
                await checked(voice_invites.revoke(self, session))
                destination = self.bot.get_channel(session['destination'])
                if destination and session.get('message'):
                    try:
                        message = await checked(destination.fetch_message(session['message']))
                        if message.author.id != self.bot.user.id:
                            raise RuntimeError('Voice invite card author mismatch')
                        await checked(message.edit(content=voice_invites.content(message.content, session, ended=True),
                                           allowed_mentions=discord.AllowedMentions.none()))
                    except discord.NotFound:
                        pass
            return
        if not plan and session.get('community_owner'):
            await self.sync_community_room(channel, session, clear=ended)
        if session.get('id') and not session.get('plan_id'):
            latest = await checked(run_stats(squad_interest.latest_card_post,session['id']))
            if latest and latest['state']=='sent' and latest['message_id'] and session.get('message')!=latest['message_id']:
                session['message']=latest['message_id']
                self.save()
        destination = self.bot.get_channel(session["destination"])
        if not destination:
            if ended and session.get('voice_invite'):
                await checked(voice_invites.revoke(self, session))
            raise RuntimeError("Squad card destination unavailable")
        if session.get('voice_invite') and not ended:
            await checked(voice_invites.prepare(self, channel, session, check=check))
            if session['voice_invite']['state'] == 'revoking':
                await checked(voice_invites.revoke(self, session))
            check()
        members = humans(channel) if channel else []
        names = session["participants"] if ended else {str(m.id): m.display_name for m in members}
        from features.squad_notify_confirm import requires_confirmation
        if requires_confirmation(channel, session):
            session['fc_notification_gate'] = True
        profile = game_profile(channel, session)
        game_label=session.get("game") or GAME_LABELS.get(profile, profile) or (session.get('last_game_label','') if channel is None else '')
        if channel is not None:session['last_game_label']=game_label
        game = discord.utils.escape_markdown(game_label)
        mode = discord.utils.escape_markdown(session.get("mode", ""))
        missing = session.get("missing")
        if ended:
            title, colour = "🎟️ 本局紀念票 · 已結束", 0x4087DE
        elif missing is not None and missing > 0:
            title, colour = f"🙌 缺 {missing} 人，歡迎加入！", 0x57F287
        else:
            title, colour = "🟢 組隊中 · 歡迎加入", 0x57F287
        lines = []
        game_mode = " · ".join(part for part in (game, mode) if part)
        if game_mode:
            lines.append(f"🎮 {game_mode}")
        if ended:
            minutes = max(0, int((session["ended"] - session["started"]) // 60))
            hours, remaining = divmod(minutes, 60)
            duration = f"{hours} 小時 {remaining} 分鐘" if hours else f"{remaining} 分鐘"
            lines.append(f"⏱️ <t:{int(session['started'])}:f> – <t:{int(session['ended'])}:t> · {duration}")
            lines.append(f"👥 累計曾到場 {len(names)} 人（不重複）")
        else:
            if session.get('started') is not None:
                lines.append(f"🕙 <t:{int(session['started'])}:f> 開始")
            if missing is not None and missing > 0:
                lines.append(f"🙋 尚欠 {missing} 人")
            lines.append(f"👥 目前在房 {len(names)} 人")
            lines.append(f"📍 <#{channel.id}>")
            from features.squad_card_fc import enabled, details
            if enabled(channel, session):
                lines.append(details(channel, session))
                if session.get('fc_drop_in') is False:
                    title = '🟡 組隊中 · 暫不接受中途加入'
                elif channel.user_limit and len(channel.members) >= channel.user_limit:
                    title = '🟡 組隊中 · 房間已滿'
        embed = discord.Embed(title=title, description="\n".join(lines), colour=colour)
        if not ended and session.get('recruit_rank'):
            from features.voice_rank import add_field
            add_field(embed, channel, session)
        if ended:
            embed.set_footer(text='曾到場不代表同時遊玩；時長為房間場次時間。')
        value = interest_topic(channel, session)
        if value:
            session['last_interest_topic']=value
            if ended:
                session["interest_topic"] = value
            await checked(run_stats(squad_interest.remember, value))
        def current_card_payload():
            # The directory may change while fetching a message or reserving a post.
            # Resolve the optional link once, directly before its Discord write.
            if ended:
                return dict(embed=embed, view=FootprintView(self, value))
            from features.squad_community import matching_community, add_community_field
            if plan:
                from cogs.squad_plans import PlanView, card
                community = matching_community(self.bot, plan.get('community_key'), plan['game'])
                return dict(embed=card(plan, destination.guild, community=community),
                            view=PlanView(plans, plan, show_community=community is not None))
            community = (matching_community(self.bot, session['community_key'], room_game(channel, session))
                         if session.get('community_key') else None)
            result = deepcopy(embed) if community else embed
            add_community_field(result, community)
            return dict(embed=result, view=CardView(self, str(channel.id), session,
                                                    show_community=community is not None))

        kwargs = dict(allowed_mentions=discord.AllowedMentions.none())
        if session.get("message"):
            try:
                message = await checked(destination.fetch_message(session["message"]))
                if ended and session.get('id'):
                    await checked(self.finish_footprint(destination, message, session, embed, FootprintView(self, value), value,
                                                        game_label=game_label))
                    if plan:
                        closed = plans.book.sync_session(plan['id'], plan['voice'], session['id'],
                                                         ended=True, footprint=session.get('footprint'))
                        if closed:
                            await checked(plans.refresh(closed))
                    return
                await checked(run_stats(squad_participants.save, message.id, config.GUILD_ID, destination.id, names))
                content = None if ended else message.content
                if session.get('voice_invite'):
                    content = voice_invites.content(content, session, ended=ended)
                if plan and not ended:
                    latest = plans.book.get(plan['id'])
                    if not latest or latest.get('revision') != plan.get('revision'):
                        if latest:
                            async with plans.lock:
                                await checked(plans.refresh_card(plans.book.get(plan['id'])))
                        return True
                await checked(message.edit(content=content, **current_card_payload(), **kwargs))
                if plan and not ended:
                    # A roster or room edit may have finished during the Discord requests.
                    latest = plans.book.get(plan['id'])
                    if latest and latest.get('revision') != plan.get('revision'):
                        async with plans.lock:
                            await checked(plans.refresh_card(plans.book.get(plan['id'])))
                        return True
                if session.get('voice_invite', {}).get('scope_stopped'):
                    invite_trial.render_succeeded(self, session)
                session["dirty"] = False
                session.pop('share_waiting', None)
                if value:
                    await checked(run_stats(squad_interest.track_card, value['id'], destination.id,
                                    session['message'], '' if ended else session['id']))
                if ended and value:
                    self.bot.add_view(FootprintView(self, value))
                if not ended and not existing_only:
                    await checked(self.notify_interested(channel, session))
                return True
            except discord.NotFound:
                if existing_only:
                    session['fc_deleted_card'] = session['message']
                    session['missing_card'] = True
                    session['dirty'] = False
                    self.save()
                    return False
                if session.get('voice_invite') and not ended:
                    session['missing_card'] = True
                    self.save()
                    return  # Sharing never replaces a deliberately deleted canonical card.
                if plan:
                    session['missing_card'] = True
                    if ended:
                        plans.book.sync_session(plan['id'], plan['voice'], session['id'], ended=True)
                    self.save()
                    return
                if ended:
                    return  # Do not repost a deliberately deleted card as a footprint.
        # Notify only on the original card, never on edits or replacement cards.
        first_id = session.get("first_member")
        if (not ended and not session.get("message") and not requires_confirmation(channel, session)
                and first_id in {m.id for m in members}):
            kwargs["content"] = f"<@{first_id}> 想找隊友？按「招募設定」選擇模式及人數；全部選填。"
            kwargs["allowed_mentions"] = discord.AllowedMentions(
                users=[discord.Object(id=first_id)], roles=False, everyone=False, replied_user=False)
        if session.get('voice_invite'):
            kwargs['content'] = voice_invites.content(kwargs.get('content'), session, ended=ended)
        ready=getattr(self.bot,'is_ready',None)
        if callable(ready) and not ready():return
        attempt = await run_stats(squad_interest.begin_card_post,session['id'],destination.id,channel.id) if session.get('id') else None
        try:
            ready_to_send = not callable(ready) or ready()
            if ready_to_send:
                check()
                kwargs.update(current_card_payload())
        except BaseException:
            # The send has not started: all failures here (including scope drift)
            # are definite non-sends, not uncertain network outcomes.
            if attempt:
                await run_stats(squad_interest.finish_card_post, attempt, rejected=True)
            raise
        if not ready_to_send:
            if attempt:
                await run_stats(squad_interest.finish_card_post, attempt, rejected=True)
            return
        if requires_confirmation(channel, session):
            kwargs['silent'] = True
        try:
            message = await destination.send(**kwargs)
        except discord.HTTPException as exc:
            if attempt and 400<=exc.status<500 and exc.status!=408:
                await checked(run_stats(squad_interest.finish_card_post,attempt,rejected=True))
            raise
        session["message"] = message.id
        if attempt:
            await checked(run_stats(squad_interest.finish_card_post,attempt,message_id=message.id))
        await checked(run_stats(squad_participants.save, message.id, config.GUILD_ID, destination.id, names))
        session["dirty"] = False
        session.pop('share_waiting', None)
        self.save()
        if value:
            await checked(run_stats(squad_interest.track_card, value['id'], destination.id,
                            message.id, '' if ended else session['id']))
        if not ended:
            await checked(self.notify_interested(channel, session))

    async def finish_footprint(self, destination, original, session, embed, view, value, *, game_label=""):
        """Journal the separate closing post before sending; never replay uncertainty."""
        async with shared_async_lock('squad-footprint', config.GUILD_ID, session['id']):
            await original.edit(content='本局已結束 · 正在整理足跡', embed=None,
                                view=MainMenuView(), allowed_mentions=discord.AllowedMentions.none())
            # Legacy footprint eligibility is presentation only, not proof of concurrent play.
            qualified = len(session['participants']) >= 2 and session['ended'] - session['started'] >= 60
            if not qualified:
                await original.edit(content='本局已結束', embed=None, view=MainMenuView(),
                                    allowed_mentions=discord.AllowedMentions.none())
                await run_stats(squad_interest.forget_card, original.id)
                session['dirty'] = False
                return
            record = game_id_reunion.closing_record(session, destination.id)
            journal_id = session['id'] + ':footprint'
            latest = await run_stats(squad_interest.latest_card_post, journal_id)
            footprint_id = latest['message_id'] if latest and latest['state'] == 'sent' else None
            if not footprint_id:
                if not self.bot.is_ready():
                    raise RuntimeError('Disconnected before footprint send')
                if record:
                    view.add_game_ids()
                    embed.set_footer(text='曾到場不代表同時遊玩；時長為房間場次時間。互加好友限曾同時在場的隊友，結束後 24 小時內有效。')
                # Use the game shown on this ticket, never an old notification gate or mode.
                files = {}
                if re.fullmatch(r"(?:EA\s*(?:SPORTS\s*)?)?FC(?:\s*\d{2})?", game_label.strip(), re.I):
                    me = getattr(getattr(destination, "guild", None), "me", None)
                    if me is not None:
                        artwork = banner_file(embed, "arena", destination.permissions_for(me))
                        if artwork:
                            files["file"] = artwork
                # A definite upload rejection can fall back once. An ambiguous result
                # stays uncertain in the journal, including on the text-only attempt.
                while True:
                    attempt = await run_stats(squad_interest.begin_card_post, journal_id, destination.id, 0)
                    try:
                        footprint = await destination.send(embed=embed, view=view,
                            allowed_mentions=discord.AllowedMentions.none(), **files)
                    except discord.HTTPException as exc:
                        if not (400 <= exc.status < 500 and exc.status != 408):
                            raise
                        await run_stats(squad_interest.finish_card_post, attempt, rejected=True)
                        if not files or (exc.status != 413 and exc.code not in (40005, 50013)):
                            raise
                        files.pop("file").close()
                        embed = embed.copy()
                        embed.set_image(url=None)
                        if not self.bot.is_ready():
                            raise
                        continue
                    footprint_id = footprint.id
                    await run_stats(squad_interest.finish_card_post, attempt, message_id=footprint_id)
                    break
            session['footprint'] = footprint_id
            if record:
                self.state.setdefault('game_id_reunions', {}).setdefault(str(footprint_id), record)
            await run_stats(squad_participants.save, footprint_id, config.GUILD_ID, destination.id, session['participants'])
            self.save()
            url = f'https://discord.com/channels/{config.GUILD_ID}/{destination.id}/{footprint_id}'
            await original.edit(content=f'本局已結束 · [查看足跡]({url})', embed=None,
                                view=MainMenuView(), allowed_mentions=discord.AllowedMentions.none())
            await run_stats(squad_interest.forget_card, original.id)
            if value:
                await run_stats(squad_interest.track_card, value['id'], destination.id, footprint_id, '')
                self.bot.add_view(FootprintView(self, value))
            await run_stats(squad_interest.link_footprint, session['id'], footprint_id)
            session['dirty'] = False

    async def menu_entry(self, interaction, *, page=0, replace=False):
        if interaction.guild_id!=config.GUILD_ID or interaction.user.bot:
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), '請喺原本伺服器使用。'),ephemeral=True)
            return
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True,thinking=True)
        from features.notification_center import show_center
        await show_center(self, interaction, page=page, replace=replace)

    async def close_finished_notices(self):
        ready=getattr(self.bot,'is_ready',None)
        if callable(ready) and not ready():return
        for row in await run_stats(squad_interest.closing_notices):
            context=row['context']
            if row['guild_id']!=config.GUILD_ID or context.get('guild')!=config.GUILD_ID:
                continue
            channel=self.bot.get_channel(context.get('channel'))
            if channel is None:
                await run_stats(squad_interest.notice_close_failed,row)
                continue
            try:
                message=await channel.fetch_message(row['message_id'])
                url=f"https://discord.com/channels/{context['guild']}/{context['channel']}/{context['card']}"
                original_url=f"https://discord.com/channels/{context['guild']}/{context['channel']}/{context.get('original_card',context['card'])}"
                if message.author.id!=self.bot.user.id or not any(link in message.content for link in (url, original_url)):
                    log.warning('Refused to close mismatched squad notice: message=%s',row['message_id'])
                    await run_stats(squad_interest.notice_close_failed,row)
                    continue
                if callable(ready) and not ready():return
                await message.edit(content=f'本局已結束 · [查看足跡]({url})',
                    view=MainMenuView(),allowed_mentions=discord.AllowedMentions.none())
                await run_stats(squad_interest.forget_card,message.id)
                await run_stats(squad_interest.notice_closed,row)
            except discord.NotFound:
                await run_stats(squad_interest.forget_card,row['message_id'])
                await run_stats(squad_interest.notice_closed,row)
            except discord.HTTPException:
                log.exception('Could not close ended squad notice: message=%s',row['message_id'])
                await run_stats(squad_interest.notice_close_failed,row)

    @commands.Cog.listener()
    async def on_disconnect(self):
        # Missed voice events cannot preserve reciprocal ID consent.
        self._game_id_boot = uuid.uuid4().hex
        self._game_id_epochs = {}
        voice_invites.observe_connection(self, connected=False)
        async with self.lock:
            for session in self.state['sessions'].values():
                session.pop('empty_since', None)
                if not session.get('message') or session.get('share_waiting'):
                    session['qualified']=None
            self.save()

    @commands.Cog.listener()
    async def on_ready(self):
        voice_invites.observe_connection(self, connected=True)

    @commands.Cog.listener()
    async def on_resumed(self):
        voice_invites.observe_connection(self, connected=True)

    async def refresh_interest_cards(self, value):
        # An old mode button can also trigger a refresh outside startup.
        value = dict(value, id=await run_stats(squad_interest.canonical_scope, value['id']))
        unchanged = updated = 0
        for record in await run_stats(squad_interest.cards, value['id']):
            destination = self.bot.get_channel(record['channel_id'])
            if destination is None:
                continue
            try:
                message = await destination.fetch_message(record['message_id'])
                if message.author.id != self.bot.user.id or not message.embeds:
                    await run_stats(squad_interest.forget_card, record['message_id'])
                    continue
                embed = deepcopy(message.embeds[0])
                legacy = squad_participants.compact_legacy(embed)
                if legacy:
                    await run_stats(squad_participants.preserve_legacy, message.id, value['guild_id'], destination.id, legacy)
                remove_public_interest_fields(embed)
                view = FootprintView(self, value)
                for key, session in self.state['sessions'].items():
                    if session.get('message') == message.id:
                        view = CardView(self, key, session)
                        break
                    if session['id'] == record['session_id']:
                        view = SessionNoticeView(self, value, key)
                        break
                if type(view) is FootprintView and game_id_reunion.lookup(self, destination.id, message.id):
                    view.add_game_ids()
                if type(view) is FootprintView and same_footprint(message, embed, view):
                    # Restore callbacks after restart without rewriting the public message.
                    self.bot.add_view(view, message_id=message.id)
                    unchanged += 1
                    continue
                await message.edit(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
                updated += 1
            except discord.NotFound:
                await run_stats(squad_interest.forget_card, record['message_id'])
            except discord.HTTPException:
                log.exception("Could not refresh interest roster: message=%s", record['message_id'])
        if unchanged or updated:
            log.info("Tracked card refresh: unchanged=%d updated=%d", unchanged, updated)

    async def notify_interested(self, channel, session):
        try:
            async with shared_async_lock('subscription-delivery',channel.guild.id if channel else config.GUILD_ID,session['id']):
                async with AsyncExitStack() as stack:
                    plans = getattr(self.bot, 'get_cog', lambda _: None)('SquadPlans')
                    if session.get('plan_id') and getattr(plans, 'lock', None):
                        await stack.enter_async_context(plans.lock)
                    await self._notify_interested_locked(channel,session)
        except Exception:
            log.exception('Could not start subscription delivery: session=%s',session.get('id'))

    async def _notify_interested_locked(self, channel, session, retry_batch=None, *, fc_confirmation=None):
        from features.squad_notify_confirm import requires_confirmation
        gated = requires_confirmation(channel, session)
        # No persisted flag, background poll, recovered card or staff retry is intent.
        if gated and (fc_confirmation is None or not fc_confirmation.active or not fc_confirmation.valid()):
            return False
        if session.get('missing_card'):
            return
        sent_count, uncertain = 0, False
        try:
            if session['id'] in self.interest_baseline and retry_batch is None and not gated:
                return  # Deployments never tag people for a game already in progress.
            value = interest_topic(channel, session)
            if value is None:
                return
            destination = self.bot.get_channel(session['destination'])
            guild = channel.guild
            def route_current(members):
                if not layout_for(guild):
                    return True
                current = guild.get_channel(channel.id)
                routes = route_table(self.state.get('settings') or {})
                if (current is not channel or destination is None or guild.get_channel(destination.id) is not destination
                        or voice_destination(current, routes) != destination.id or session['destination'] != destination.id):
                    return False
                if not reserved_channel(current):
                    return True
                from features.central_voice import can_join, entry_game, room_game
                game = room_game(current)
                return bool(game and all(member and entry_game(destination, member) == game and can_join(current, member)
                                         for uid, fetched in members.items() for member in (fetched, guild.get_member(uid))))

            if not route_current({}):
                return False
            permission_voice = fc_confirmation.voice if gated else channel
            permission_destination = fc_confirmation.destination if gated else destination
            ids = (await run_stats(squad_interest.unreserved_members, session['id'], value['id'])
                   if gated else await run_stats(squad_interest.members, value['id']))
            from features.squad_plans import reminder_recipients
            plans = getattr(self.bot, 'get_cog', lambda _: None)('SquadPlans')
            plan = plans.book.get(session['plan_id']) if plans and session.get('plan_id') else None
            if session.get('plan_id') and (not plan or plan['status'] != 'live' or plan.get('session') != session['id']):
                return
            plan_users = reminder_recipients(plan) if plan else set()
            # Each consent authorizes independently. Leaving a plan or turning
            # off its reminder must not cancel an existing game subscription.
            ids = sorted(set(ids) | plan_users)
            if not humans(channel) or session.get('ended') is not None:
                return
            present = {m.id for m in humans(channel)}
            eligible = []
            recipient_members = {}
            for uid in ids:
                try:
                    member = await guild.fetch_member(uid)
                except discord.HTTPException:
                    continue
                if member is None or member.bot or uid in present:
                    continue
                voice_perms = permission_voice.permissions_for(member)
                text_perms = permission_destination.permissions_for(member)
                if voice_perms.view_channel and voice_perms.connect and text_perms.view_channel:
                    eligible.append(uid)
                    recipient_members[uid] = member
            if gated and (not fc_confirmation.valid() or set(eligible) != set(fc_confirmation.recipients)):
                return False
            await run_stats(squad_interest.remember, value)
            if gated:
                if (not await fc_confirmation.refresh_permissions()
                        or not all(fc_confirmation.member_allowed(recipient_members[uid]) for uid in eligible)):
                    return False
            if not route_current(recipient_members):
                return False
            if retry_batch is None:
                reserved = await run_stats(squad_interest.reserve, session['id'], value['id'], eligible,
                                           plan_users=plan_users, session_once=gated,
                                           expected_members=ids if gated else None)
                if gated and not reserved:
                    return False
            await run_stats(squad_interest.delivery_context,session['id'],value['id'],
                            dict(guild=guild.id,channel=destination.id,card=session['message'],voice=channel.id))
            batches = await run_stats(squad_interest.pending_deliveries, session['id'], value['id'])
            if retry_batch is not None:batches=[b for b in batches if b[0]==retry_batch]
            if not batches:
                return
            label = discord.utils.escape_markdown(value['label'])
            url = f"https://discord.com/channels/{guild.id}/{destination.id}/{session['message']}"
            for batch_id, batch in batches:
                if gated and not fc_confirmation.valid():
                    return dict(status='stopped', sent=sent_count)
                async with shared_async_lock('subscription-consent',guild.id,value['id']):
                    revision=await run_stats(squad_interest.claim_delivery,session['id'],value['id'],batch_id,
                                             require_origins=True)
                    if not revision:
                        continue
                    current_plan = plans.book.get(session['plan_id']) if plan else None
                    current_plan_users = reminder_recipients(current_plan) if (
                        current_plan and current_plan['status'] == 'live'
                        and current_plan.get('session') == session['id']) else set()
                    batch=await run_stats(squad_interest.delivery_users,session['id'],value['id'],batch_id,revision,
                                          plan_users=current_plan_users)
                    present={m.id for m in humans(channel)}
                    allowed=[]
                    batch_members = {}
                    for uid in batch:
                        try:
                            member = await guild.fetch_member(uid)
                        except discord.HTTPException:
                            continue
                        if member and not member.bot and uid not in present:
                            vp=permission_voice.permissions_for(member)
                            if vp.view_channel and vp.connect and permission_destination.permissions_for(member).view_channel:
                                allowed.append(uid)
                                batch_members[uid] = member
                    batch=allowed
                    if not batch:
                        await run_stats(squad_interest.finish_delivery,session['id'],value['id'],batch_id,expected_revision=revision)
                        continue
                    mentions = " ".join(f"<@{uid}>" for uid in batch)
                    ready=getattr(self.bot,'is_ready',None)
                    if callable(ready) and not ready():
                        await run_stats(squad_interest.finish_delivery,session['id'],value['id'],batch_id,retry=True,expected_revision=revision)
                        return dict(status='stopped', sent=sent_count) if gated else None
                    if gated and (not await fc_confirmation.refresh_permissions()
                                  or not all(fc_confirmation.member_allowed(batch_members[uid]) for uid in batch)):
                        await run_stats(squad_interest.finish_delivery,session['id'],value['id'],batch_id,
                                        retry=True,expected_revision=revision)
                        return dict(status='stopped', sent=sent_count)
                    if not route_current(batch_members):
                        await run_stats(squad_interest.finish_delivery, session['id'], value['id'], batch_id,
                                        retry=True, expected_revision=revision)
                        return dict(status='stopped', sent=sent_count)
                    try:
                        uncertain = True
                        message=await destination.send(
                            f"{mentions}｜🎮 **{label}** 開局了！[查看召人卡]({url})",
                            suppress_embeds=True, view=MainMenuView(),
                            allowed_mentions=discord.AllowedMentions(
                                users=[discord.Object(id=uid) for uid in batch], roles=False,
                                everyone=False, replied_user=False))
                    except discord.HTTPException as exc:
                        if 400<=exc.status<500 and exc.status!=408:
                            uncertain = False
                            await run_stats(squad_interest.finish_delivery,session['id'],value['id'],batch_id,retry=True,expected_revision=revision)
                        raise
                    uncertain = False
                    sent_count += len(batch)
                    await run_stats(squad_interest.finish_delivery,session['id'],value['id'],batch_id,message_id=message.id,expected_revision=revision)
            await self.refresh_interest_cards(value)
            return dict(status='sent', sent=sent_count) if gated else None
        except Exception:
            log.exception("Next-session notification failed: session=%s", session.get('id'))
            if gated:
                return dict(status='uncertain' if uncertain else 'failed', sent=sent_count)

    async def reconcile(self):
        from features.central_layout import layout_for
        from features.game_routing import route_table, voice_destination
        ready = getattr(self.bot,'is_ready',None)
        if callable(ready) and not ready():
            return
        guild = self.bot.get_guild(config.GUILD_ID)
        settings = self.state["settings"]
        if not guild or not settings:
            return
        routes = settings.get("routes", {})
        if "category" in settings:
            routes = {str(settings["category"]): settings["destination"], **routes}
        now = time.time()
        if layout_for(guild):
            routes = route_table(settings)
        channels = {str(c.id): c for c in guild.voice_channels
                    if c != guild.afk_channel and voice_destination(c, routes)}
        # A partial move or missing permission snapshot is not an empty room.
        # Pause any affected session until its original binding is verifiable.
        if layout_for(guild):
            for room in guild.voice_channels:
                key = str(room.id)
                session = self.state["sessions"].get(key)
                if session and reserved_channel(room):
                    if not channels.get(key) or voice_destination(room, routes) != session.get('destination'):
                        channels[key] = None
        for key in list(set(channels) | set(self.state["sessions"])):
            try:
                channel = channels.get(key)
                if channel is None and key in channels:
                    continue
                members = humans(channel) if channel else []
                session = self.state["sessions"].get(key)
                if channel is not None and session and session.get('ended') is None and session.get('voice_invite'):
                    await invite_trial.enforce(self, channel, session)
                if session and session.get('id'):
                    latest=await run_stats(squad_interest.latest_card_post,session['id'])
                    if latest and latest['state']=='sent' and latest['message_id'] and not session.get('plan_id'):
                        session['message']=latest['message_id']
                if not members:
                    getattr(self, 'startup_occupied', set()).discard(key)
                if not members or (session and session.get('ended') is not None):
                    if session:
                        if channel is not None and session.get('message') and session.get('ended') is None:
                            session.setdefault('empty_since', now)
                            self.save()
                            if now - session['empty_since'] < 30:
                                continue
                        session.setdefault("ended", now)
                        self.save()  # Persist terminal state before any awaited finalization.
                        if session.get('community_owner'):
                            await self.sync_community_room(channel, session, clear=True)
                        await run_stats(squad_interest.end_session,session['id'])
                        if session.get('voice_invite'):
                            if not await voice_invites.close_session(self, channel, session):
                                continue
                        elif session.get("message"):
                            await self.render(channel, session, ended=True)
                        if session.get('voice_invite'):
                            voice_invites.retire(self, session)
                        del self.state["sessions"][key]
                        self.save()
                    continue
                if not session:
                    if len(members) < 1:
                        continue
                    destination = voice_destination(channel, routes)
                    if not destination:
                        continue
                    session = dict(id=uuid.uuid4().hex, started=now, qualified=now,
                                   participants={}, destination=destination,
                                   first_member=min(members, key=lambda m: getattr(self, "arrivals", {}).get(
                                       (channel.id, m.id), now)).id)
                    from features.voice_rank import capture
                    capture(channel, session)
                    self.state["sessions"][key] = session
                    if key in getattr(self, "startup_occupied", set()):
                        self.interest_baseline.add(session["id"])
                session.pop('empty_since', None)
                if callable(ready) and ready():
                    game_id_reunion.observe(channel, session)
                before = dict(session["participants"])
                session["participants"].update({str(m.id): m.display_name for m in members})
                roster = sorted(m.id for m in members)
                display = {str(m.id): m.display_name for m in members}
                changed = roster != session.get("roster") or display != session.get("display") or session.get("dirty", False)
                from features.squad_plans import PlanBook
                plans = getattr(self.bot, 'get_cog', lambda _: None)('SquadPlans')
                if isinstance(getattr(plans, 'book', None), PlanBook):
                    linked = plans.book.for_voice(channel.id)
                    changed = changed or bool(linked and linked['id'] != session.get('plan_id'))
                if session.get('voice_invite'):
                    voice_invites.sync_presence(self, channel, session)
                if not session.get("message"):
                    if len(members) < 1:
                        session["qualified"] = None
                    elif session.get("qualified") is None:
                        session["qualified"] = now
                    elif now - session["qualified"] >= 30:
                        if await self.render(channel, session) is False:
                            if before != session['participants']:
                                self.save()
                            continue
                elif changed or (not session.get('voice_invite', {}).get('scope_stopped')
                        and session.get('voice_invite', {}).get('state') in {'requested', 'active', 'revoking'} and (
                        session['voice_invite'].get('check_at', 0) <= now
                        or session['voice_invite'].get('expires', float('inf')) <= now)):
                    if await self.render(channel, session) is False:
                        if before != session['participants']:
                            self.save()
                        continue
                if session.get('message') and not session.get('share_waiting'):
                    await self.notify_interested(channel,session)
                # Commit the roster only after rendering succeeds so a failed edit
                # remains pending and is retried by the next reconciliation.
                session["roster"] = roster
                session["display"] = display
                if changed or before != session["participants"]:
                    self.save()
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("Squad card update failed: channel=%s; continuing other sessions", key)

    @tasks.loop(seconds=5)
    async def tick(self):
        try:
            async with self.lock:
                await self.reconcile()
                game_id_reunion.prune(self)
                await self.close_finished_notices()
            now = time.time()
            if now >= getattr(self, '_next_reunion_cleanup', 0):
                from features.squad_plans import tonight_end
                self._next_reunion_cleanup = now + 300
                await run_stats(squad_participants.prune_reunions)
                from features import tonight_matching
                await run_stats(tonight_matching.prune)
                from features import club_squad_store
                await run_stats(club_squad_store.prune)
                self._next_reunion_cleanup = tonight_end(now)
            task = getattr(self, '_community_retry_task', None)
            if self.state.get('community_name_updates') and (task is None or task.done()):
                self._community_retry_task = asyncio.create_task(self.retry_community_names())
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            log.exception("Failed to reconcile squad cards; retrying next tick")

    @tick.before_loop
    async def before_tick(self):
        await self.bot.wait_until_ready()
        for value in await run_stats(squad_interest.topics, canonical_only=True):
            try:
                await self.refresh_interest_cards(value)
            except Exception:
                log.exception("Could not hide legacy subscription fields: topic=%s", value["id"])
        guild = self.bot.get_guild(config.GUILD_ID)
        self.startup_occupied = {str(c.id) for c in getattr(guild, "voice_channels", []) if humans(c)}
        # Unpublished timers restart: offline time cannot establish continuous presence.
        for session in self.state["sessions"].values():
            session.pop('empty_since', None)
            if not session.get("message"):
                session["qualified"] = None
            else:
                session.pop("roster", None)  # Refresh existing cards after a deployment.
        self.save()

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.guild.id != config.GUILD_ID or before.channel == after.channel:
            return
        if not member.bot:
            from features.game_id_ui import presence_changed
            presence_changed(self, member.guild.id, member.id)
            voice_invites.observe_voice(self, before.channel, after.channel)
        if before.channel:
            self.arrivals.pop((before.channel.id, member.id), None)
        if after.channel and not member.bot:
            self.arrivals[(after.channel.id, member.id)] = time.time()
        try:
            async with self.lock:
                await self.reconcile()
        except Exception:
            log.exception("Failed to update squad card after voice change")

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        if str(channel.id) in self.state["sessions"]:
            async with self.lock:
                await self.reconcile()

    async def test_entry(self, interaction: discord.Interaction):
        destination = interaction.channel
        category = getattr(destination, 'category', None)
        if (interaction.guild_id != config.GUILD_ID or not is_server_admin(interaction.user)
                or not isinstance(destination, discord.TextChannel) or category is None
                or '測試' not in category.name):
            await interaction.response.send_message('請在功能測試區的文字頻道使用。', ephemeral=True)
            return
        voice = next((c for c in category.voice_channels if not humans(c)), None)
        if voice is None:
            await interaction.response.send_message('測試區需要一個沒有成員的語音頻道。', ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        now = time.time()
        session = dict(id='test-' + uuid.uuid4().hex, started=now-90, destination=destination.id,
                       participants={'test-a': '測試玩家 A', 'test-b': '測試玩家 B'},
                       game='測試遊戲', mode='卡片流程測試', profile='other')
        self.interest_baseline.add(session['id'])  # Never notify real subscribers.
        async with self.lock:
            try:
                await self.render(voice, session)
                original = await destination.fetch_message(session['message'])
                original_url = original.jump_url
                notice = await destination.send(f'【測試】開局提醒 · [查看召人卡]({original_url})',
                    suppress_embeds=True, view=MainMenuView(), allowed_mentions=discord.AllowedMentions.none())
                await destination.send('【測試】這則訊息模擬中途聊天，足跡卡應出現在它之後。',
                    allowed_mentions=discord.AllowedMentions.none())
                session['ended'] = now
                await self.render(voice, session, ended=True)
                footprint_id = session['footprint']
                # Retry the production finalizer; the journal must reuse the same post.
                await self.render(voice, session, ended=True)
                assert session['footprint'] == footprint_id
                footprint = await destination.fetch_message(footprint_id)
                await notice.edit(content=f'【測試】本局已結束 · [查看足跡]({footprint.jump_url})',
                    view=MainMenuView(), allowed_mentions=discord.AllowedMentions.none())
                original = await destination.fetch_message(original.id)
                assert not original.embeds
                assert [c.custom_id for row in original.components for c in row.children] == ['entry:menu:v2']
                assert footprint.jump_url in original.content
                controls = [c.custom_id for row in footprint.components for c in row.children]
                assert footprint.embeds and len(controls) == 6
                assert 'entry:menu:v2' in controls
                assert footprint.id > notice.id
                assert [c.custom_id for row in notice.components for c in row.children] == ['entry:menu:v2']
                assert not original.mentions and not footprint.mentions
                await interaction.followup.send(
                    f'測試通過：[查看足跡]({footprint.jump_url})\n舊卡只保留主選單；新卡位於聊天之後；重試沒有重發。\n使用模擬參與資料，未測真人進出語音。',
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                log.exception('Squad test incomplete: session=%s', session['id'])
                await interaction.followup.send('測試未完成，請保留現有卡片供核對。', ephemeral=True)
            finally:
                self.interest_baseline.discard(session['id'])

    @app_commands.command(name='squad_invite_trial', description='管理員私人設定／查看／停用精確範圍語音邀請試行')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.choices(action=[app_commands.Choice(name='設定試行', value='configure'),
                                  app_commands.Choice(name='查看狀態', value='status'),
                                  app_commands.Choice(name='停用試行', value='disable')])
    async def squad_invite_trial(self, interaction: discord.Interaction, action: str,
                                 category: discord.CategoryChannel | None = None,
                                 destination: discord.TextChannel | None = None,
                                 tester_one: discord.Member | None = None,
                                 tester_two: discord.Member | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        if interaction.guild_id != config.GUILD_ID or action not in {'configure', 'status', 'disable'}:
            await interaction.followup.send('請在原伺服器使用指定管理操作。', ephemeral=True)
            return
        try:
            guild = await self.bot.fetch_guild(interaction.guild_id)
            actor = await guild.fetch_member(interaction.user.id)
            if not is_server_admin(actor):
                raise invite_trial.TrialDenied('只限有管理伺服器權限的管理員設定試行。')
            async with self.lock:
                if action == 'configure':
                    value = await invite_trial.configuration(self, guild, interaction, category, destination,
                        [member for member in (tester_one, tester_two) if member is not None])
                    self.state['voice_invite_trial'] = value
                    self.save()
                elif action == 'disable':
                    self.state['voice_invite_trial'] = {'schema': 1, 'enabled': False}
                    self.save()  # Persist shutdown before any awaited revocation or card edit.
                if action != 'status':
                    for key, session in self.state['sessions'].items():
                        if session.get('voice_invite'):
                            await invite_trial.enforce(self, self.bot.get_channel(int(key)), session)
                value = invite_trial.settings(self)
                if value is None:
                    text = '語音邀請試行：已關閉。原有房控、招募卡及通知照常；已知邀請撤銷／URL清理如失敗會按退避處理。'
                else:
                    testers = '、'.join(f'<@{uid}>' for uid in value['testers'])
                    text = (f"語音邀請試行：已啟用精確範圍\n伺服器：{value['guild']}\n"
                            f"分類：{value['category']}\n目的地：<#{value['destination']}>\n"
                            f"試行帳號：{testers}\n只限白名單開房者／管理員身處該分類的小隊房使用，未向全伺服器開放。")
        except (invite_trial.TrialDenied, discord.HTTPException, OSError, TimeoutError) as exc:
            text = str(exc) if isinstance(exc, invite_trial.TrialDenied) else '暫時無法核實設定或權限；請查看狀態後再試。'
        await interaction.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name='squad_recover', description='核對並連結發送結果不明嘅現有召人卡')
    @app_commands.guild_only()
    @app_commands.check(lambda i: is_server_admin(i.user))
    async def squad_recover(self, interaction: discord.Interaction, channel: discord.VoiceChannel, message_id: str):
        if interaction.guild_id!=config.GUILD_ID or not is_server_admin(interaction.user) or not message_id.isdigit():
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), '請喺本伺服器提供現有訊息 ID。'),ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True,thinking=True)
        async with self.lock:
            session=self.state['sessions'].get(str(channel.id))
            post=await run_stats(squad_interest.uncertain_card,session['id']) if session else None
            if not post or not humans(channel):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), '未有可核對嘅進行中發卡紀錄。'),ephemeral=True);return
            destination=self.bot.get_channel(post['destination'])
            try:
                message=await destination.fetch_message(int(message_id))
            except (discord.HTTPException,AttributeError):
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), '讀取唔到指定訊息，紀錄保持待查。'),ephemeral=True);return
            join_url=f'https://discord.com/channels/{config.GUILD_ID}/{channel.id}'
            components=[c for row in message.components for c in row.children]
            links=[getattr(c,'url',None) for c in components]
            controls=[getattr(c,'custom_id',None) for c in components]
            if not message.embeds or f"squad:{session['id']}" not in controls or message.author.id!=self.bot.user.id or join_url not in links or message.created_at.timestamp()<post['stamp']-5:
                await interaction.followup.send(wording_text(getattr(interaction, "user", None), '訊息作者、語音連結或時間唔吻合，紀錄保持待查。'),ephemeral=True);return
            await run_stats(squad_interest.finish_card_post,post['attempt'],message_id=message.id)
            session['message']=message.id
            self.interest_baseline.add(session['id'])
            self.save()
            await self.render(channel,session)
        await interaction.followup.send('已連結現有召人卡；沒有重發卡片或補 tag。',ephemeral=True)

    @app_commands.command(name="squad_setup", description="設定自動組隊卡：一人留滿30秒後發召人卡")
    @app_commands.guild_only()
    @app_commands.check(lambda i: is_server_admin(i.user))
    async def squad_setup(self, interaction: discord.Interaction,
                          category: discord.CategoryChannel, destination: discord.TextChannel):
        from features.central_layout import layout_for
        layout = layout_for(interaction.guild)
        if layout and (category.id in (layout.chat_category_id, layout.hub_category_id, layout.active_category_id)
                       or layout.reserved(destination)
                       or any(g.chat_id == destination.id or g.route_id == category.id for g in layout.games)):
            await interaction.response.send_message('集中分類不可共用一條招募路由。請核對各遊戲原有設定。', ephemeral=True)
            return
        permissions = destination.permissions_for(interaction.guild.me)
        if not all((permissions.view_channel, permissions.send_messages,
                    permissions.embed_links, permissions.read_message_history)):
            await interaction.response.send_message(wording_text(getattr(interaction, "user", None), "Bot 喺狀態卡頻道需要查看、發訊息、嵌入連結及讀取歷史權限。"), ephemeral=True)
            return
        async with self.lock:
            settings = self.state["settings"]
            routes = dict(settings.get("routes", {}))
            if "category" in settings:
                routes.setdefault(str(settings["category"]), settings["destination"])
            routes[str(category.id)] = destination.id
            self.state["settings"] = {"routes": routes}
            self.save()
        task = self.tick.get_task()
        loop_status = "running" if self.tick.is_running() else "stopped"
        if task and task.done() and not task.cancelled() and task.exception():
            self.last_error = str(task.exception())
        channels = [c for c in interaction.guild.voice_channels if c.category_id == category.id]
        diagnostics = [f"{c.name}: humans={len(humans(c))}, session={self.state['sessions'].get(str(c.id), {}).get('qualified')}, card={self.state['sessions'].get(str(c.id), {}).get('message')}" for c in channels]
        diagnostic_text = "\n".join(diagnostics)[:1000]
        await interaction.response.send_message(
            'loop={0}; error={1}\n{2}\n已設定：監察 {3}；組隊卡發到 {4}{5}'.format(loop_status, self.last_error, diagnostic_text, category.name, destination.mention, wording_text(getattr(interaction, 'user', None), '。一人以上連續30秒出卡；散 band 轉足跡。')), ephemeral=True)


async def setup(bot):
    await bot.add_cog(SquadCards(bot), guild=TARGET)
