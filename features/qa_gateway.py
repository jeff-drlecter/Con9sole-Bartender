"""A separate guild cache on the existing discord.py 2.7.1 gateway.

Do not use a Cog listener as a firewall: the SDK routes views and commands
before dispatch, and updates the shared User cache even earlier.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from copy import copy
from functools import partial

import discord
from discord.state import ConnectionState

from features.qa_layout import (
    ACTIVE_CATEGORY_ID, CHAT_CATEGORY_ID, CHAT_HUBS, GAME_ROLES, GUILD_ID, HUB_CATEGORY_ID, HUBS, SAMPLE_IDS,
)
from features.qa_rooms import QARooms
from features import qa_open, qa_relay, qa_relay_ui
from features.qa_guard import can_open, designated, limited_bot

log = logging.getLogger(__name__)
_GUILD_EVENTS = {"GUILD_CREATE", "GUILD_UPDATE", "GUILD_DELETE"}
_CACHE_EVENTS = _GUILD_EVENTS | {
    "GUILD_ROLE_CREATE", "GUILD_ROLE_UPDATE", "GUILD_ROLE_DELETE",
    "GUILD_MEMBER_ADD", "GUILD_MEMBER_UPDATE", "GUILD_MEMBER_REMOVE",
    "CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE", "VOICE_STATE_UPDATE",
}
_MENU = {"name": "menu", "type": 1, "description": "QA 私人選單・開個 Call 同進行中"}
_OPEN = {"name": "開房", "type": 1, "description": "喺呢個遊戲嘅聊天組隊頻道開 Call，私人回覆入房連結"}


def _qa_id(value):
    return value == GUILD_ID or value == str(GUILD_ID)


def _can_join(channel, member, category):
    if not isinstance(channel, discord.VoiceChannel) or channel.guild is not member.guild:
        return False
    if channel.category_id != category or channel.id in SAMPLE_IDS:
        return False
    perms = channel.permissions_for(member)
    return perms.view_channel and perms.connect


def menu_text(guild, member, rooms):
    hubs = []
    for cid in HUBS:
        channel = guild.get_channel(cid)
        if can_open(guild, member, cid) and _can_join(channel, member, HUB_CATEGORY_ID):
            hubs.append(f"<#{cid}>")
    active = [
        f"<#{room.id}>" for room in rooms.active(guild, member)
        if _can_join(room, member, ACTIVE_CATEGORY_ID)
    ]
    return "\n".join([
        "**QA・開個 Call**",
        "加入遊戲語音入口會自動移到「進行中」。亦可以喺對應聊天組隊頻道用 /開房。",
        *(hubs or ["暫時冇可連接嘅開房入口。"]),
        "", "**🟢 進行中**", *(active or ["暫時冇可加入嘅小隊。"]),
        "再用 /menu 更新房況。示範房唔列入房況。",
    ])


class QAGateway:
    def __init__(self, bot, directory):
        self.bot = bot
        self.rooms = QARooms(directory)
        self.relay = qa_relay.Relay(directory, self.rooms)
        self.state = ConnectionState(
            dispatch=self._event, handlers={}, hooks={}, http=bot.http,
            intents=discord.Intents(guilds=True, members=True, voice_states=True),
            chunk_guilds_at_startup=False, max_messages=None,
        )
        self.state._get_client = lambda: bot
        self.tasks = set()
        self.generation = 0
        self.menu_session = secrets.token_hex(4)
        self.online = False
        self.enabled = False
        self.command_ids = {}
        self.closed = False
        # DiscordWebSocket takes this table from the client on each connect.
        # Keep socket events, sequence accounting and the release veto intact.
        parsers = bot._connection.parsers
        for name, parser in list(parsers.items()):
            parsers[name] = partial(self.route, name, parser)

    def route(self, name, production, data):
        if not isinstance(data, dict):
            return production(data)
        if name == "READY":
            self.online = False
            self.pause()
            self.state.clear()
            self.command_ids = {}
            # Never add even an unavailable QA guild to production's guilds.
            if any(_qa_id(g["id"]) for g in data["guilds"]):
                data = dict(data, guilds=[g for g in data["guilds"] if not _qa_id(g["id"])])
            return production(data)
        if not _qa_id(data.get("guild_id")) and not (name in _GUILD_EVENTS and _qa_id(data.get("id"))):
            return production(data)
        try:
            if self.closed:
                return
            if name == "GUILD_CREATE":
                self.pause()
                self.state.clear()
                if data.get("unavailable") or not isinstance(data.get("voice_states"), list):
                    return
                self.state.loop = asyncio.get_running_loop()
                self.state.user = self.bot.user
                self.state.application_id = self.bot.application_id
            if name in _CACHE_EVENTS:
                self.state.parsers[name](data)
                if name == "GUILD_CREATE":
                    guild = self.state._get_guild(GUILD_ID)
                    if len(guild._voice_states) != len(data["voice_states"]):
                        raise ValueError("Incomplete QA voice snapshot")
                    for item in data["voice_states"]:
                        self._verify_voice(guild, item, initial=True)
                elif name in ("CHANNEL_CREATE", "CHANNEL_UPDATE", "CHANNEL_DELETE"):
                    self.rooms.observe_channel(self.state._get_guild(GUILD_ID), int(data["id"]))
                elif name == "VOICE_STATE_UPDATE":
                    self._verify_voice(self.state._get_guild(GUILD_ID), data, initial=False)
            elif name == "INTERACTION_CREATE" and self._is_command(data):
                interaction = discord.Interaction(data=data, state=self.state)
                self._start(self._reply(interaction, self.generation))
            elif name == "INTERACTION_CREATE" and self.enabled and data.get("type") == 3:
                action = qa_open.parse(data, self.bot.application_id, self.menu_session)
                if action is None:
                    action = qa_relay_ui.parse(data, self.bot.application_id)
                    if action and str(data["channel"]["id"]) != str(qa_relay.CHAT):
                        return
                if action:
                    interaction = discord.Interaction(data=data, state=self.state)
                    self._start(self._reply(interaction, self.generation, action))
        except Exception:
            # No payloads or member identifiers in diagnostics. Rebuild only
            # from a fresh guild snapshot after a failed cache update.
            self.pause()
            self.state.clear()
            log.warning("QA event rejected, waiting for a fresh snapshot")

    @staticmethod
    def _verify_voice(guild, item, *, initial):
        # A missing channel can be decoded as a departure by discord.py.
        # Never let that turn an occupied room into an empty-room decision.
        if not guild.get_member(int(item["user_id"])):
            raise ValueError("Unknown QA voice member")
        state = guild._voice_states.get(int(item["user_id"]))
        if item["channel_id"] is None:
            if initial or state is not None:
                raise ValueError("Unconfirmed QA departure")
        elif (state is None or not isinstance(state.channel, (discord.VoiceChannel, discord.StageChannel))
              or state.channel.id != int(item["channel_id"]) or state.channel.guild is not guild):
            raise ValueError("Unknown QA room")

    def _is_command(self, data):
        command = data.get("data") or {}
        channel = data.get("channel") or {}
        cid = channel.get("id")
        return (
            self.enabled and data.get("type") == 2 and command.get("type") == 1
            and self.command_ids.get(command.get("name")) == str(command.get("id"))
            and not command.get("options") and _qa_id(command.get("guild_id", GUILD_ID))
            and str(data.get("application_id")) == str(self.bot.application_id)
            and _qa_id(channel.get("guild_id", GUILD_ID))
            and channel.get("type") == 0 and str(data.get("channel_id", cid)) == str(cid)
            and any(str(cid) == str(chat) for chat in CHAT_HUBS)
        )

    async def _reply(self, interaction, generation, component=None):
        guild = self.state._get_guild(GUILD_ID)
        if guild is None or interaction.guild is not guild:
            return
        channel = interaction.channel
        if not isinstance(channel, discord.TextChannel) or channel.id not in CHAT_HUBS:
            return
        member = guild.get_member(interaction.user.id)
        hub_id = CHAT_HUBS[channel.id]
        role_id = GAME_ROLES.get(hub_id)
        room_button = component and component[0] == "room"
        if room_button and component[1] != channel.id:
            return

        def source():
            if (not self.enabled or generation != self.generation or guild is not self.state._get_guild(GUILD_ID)
                    or not designated(guild, member) or guild.get_channel(channel.id) is not channel
                    or channel.guild is not guild or channel.category_id != CHAT_CATEGORY_ID
                    or not isinstance(guild.get_channel(CHAT_CATEGORY_ID), discord.CategoryChannel)):
                return False
            perms = channel.permissions_for(member)
            return (perms.view_channel and perms.use_application_commands
                    and interaction.permissions.view_channel and interaction.permissions.use_application_commands)

        if not source():
            return
        mentions = discord.AllowedMentions.none()

        def consistent():
            # Compare all role IDs, including ones not yet resolved by this
            # gateway. A non-game role can deny a hub or confer elevated access.
            actor = interaction.user
            return (isinstance(actor, discord.Member) and actor.guild is guild and not actor.bot
                    and not actor.is_timed_out() and actor._roles == member._roles
                    and all(guild.get_role(rid) is not None for rid in actor._roles))

        if not consistent():
            await interaction.response.send_message(
                "角色資料更新中，請稍後再試。", ephemeral=True, allowed_mentions=mentions)
            return

        def authorized():
            return (source() and consistent() and qa_open.target(channel.id) == (hub_id, role_id)
                    and can_open(guild, member, hub_id) and guild.get_role(role_id) in interaction.user.roles)

        if not component and interaction.data["name"] == "menu":
            text = menu_text(guild, member, self.rooms)
            options = {}
            if authorized():
                relay = (channel.id == qa_relay.CHAT and hub_id == qa_relay.HUB
                         and self.relay.guild is guild and qa_relay.destination(guild) is channel)
                text += f"\n\n**開房** · {HUBS[hub_id]}，只會私人回覆入房連結。"
                if relay:
                    text += "\n🎧 **接棒示範** · 開 TFT 房，入房留滿 30 秒會喺呢度顯示你嘅名稱，散場後會留低接棒紀念票。"
                options["view"] = qa_open.view(channel.id, member.id, self.menu_session, relay=relay)
            await interaction.response.send_message(text, ephemeral=True, allowed_mentions=mentions, **options)
            return

        if not authorized():
            await interaction.response.send_message(
                "請先確認你有呢隻遊戲嘅角色同語音權限。", ephemeral=True, allowed_mentions=mentions)
            return
        if component and not room_button:
            if channel.id == qa_relay.CHAT and hub_id == qa_relay.HUB:
                await self.relay.handle(interaction, *component, authorized)
            return

        def available():
            if not authorized():
                return False
            if room_button:
                age = (discord.utils.utcnow() - interaction.message.created_at).total_seconds()
                expected = qa_open.button_id(channel.id, member.id, self.menu_session)
                if not 0 <= age <= 300 or interaction.data["custom_id"] != expected:
                    return False
            if hub_id != qa_relay.HUB:
                return True
            # The room ledger may have loaded before the relay receipts.
            # A missing/paused ledger cannot prove that a TFT room is private.
            if self.relay.guild is not guild:
                return False
            owned = self.rooms.owned(guild, member.id, hub_id)
            # A zero id is a claim in flight. A confirmed old room id must
            # never block a different room, even after an ambiguous card send.
            return not any((not s.room and s.owner == member.id)
                           or (owned is not None and s.room == owned.id)
                           for s in self.relay.sessions)

        await interaction.response.defer(ephemeral=True, thinking=True)
        room = await self.rooms.open_from_chat(member, hub_id, available) if available() else None
        text = "暫時未能開房，請確認遊戲角色、語音權限同現有小隊。"
        if room_button:
            text += " 請用 /menu 更新選單再試。"
        if room is not None and available():
            text = f"{HUBS[hub_id]} 開好喇，撳 <#{room.id}> 入房。空房 120 秒後會自動收回。"
        await interaction.edit_original_response(content=text, allowed_mentions=mentions)

    def _start(self, work):
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.warning("QA operation did not complete")

    def _event(self, event, *args):
        if event in ("guild_unavailable", "guild_remove"):
            self.pause()
            self.command_ids = {}
        elif event in ("guild_available", "guild_join") and self.online:
            self._activate()
        elif self.enabled and event == "voice_state_update":
            member, before, after = args
            self.relay.departed(member, before, after)
            self.rooms.note_activity(before, after)
            # discord.py mutates after in place on subsequent voice updates.
            self._start(self.rooms.voice_update(member, before, copy(after)))

    def pause(self):
        self.generation += 1
        self.menu_session = secrets.token_hex(4)
        self.enabled = False
        self.relay.pause()
        self.rooms.pause()

    def lifecycle(self, event):
        if event == "disconnect":
            self.online = False
            self.pause()
        elif event in ("ready", "resumed") and not self.closed:
            self.online = True
            self._activate()

    def _activate(self):
        guild = self.state._get_guild(GUILD_ID)
        if (self.closed or not self.bot.is_ready() or not self.bot.intents.voice_states or guild is None
                or not limited_bot(guild)):
            return
        self.pause()
        self._start(self._ready(guild, self.generation))

    async def _ready(self, guild, generation):
        if generation != self.generation:
            return
        if not self.command_ids:
            # Keep both receipts local until the whole QA command set is verified.
            registered = {}
            for spec in (_MENU, _OPEN):
                result = await self.bot.http.upsert_guild_command(
                    self.bot.application_id, GUILD_ID, dict(spec))
                if (generation != self.generation or not _qa_id(result.get("guild_id"))
                        or result.get("name") != spec["name"] or result.get("type") != 1
                        or str(result.get("application_id")) != str(self.bot.application_id)):
                    return
                cid = str(int(result["id"]))
                if cid in registered.values() or int(cid) <= 0:
                    return
                registered[spec["name"]] = cid
            self.command_ids = registered
        if await self.rooms.ready(guild) and generation == self.generation:
            self.enabled = True
            await self.relay.ready(guild, lambda: self.enabled and generation == self.generation)

    async def close(self):
        self.closed = True
        self.pause()
        await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
        await self.relay.close()
        await self.rooms.close()
