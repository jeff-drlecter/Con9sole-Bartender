"""Opt-in QA TFT relay. No production message dispatch, storage or member discovery."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import time
from dataclasses import asdict, dataclass

import discord

from features.qa_guard import UnsafeWrite, can_open, limited_bot, single_write
from features.qa_layout import CHAT_CATEGORY_ID, CHAT_HUBS, GUILD_ID
from features.qa_relay_ui import view

log = logging.getLogger(__name__)
CHAT = 1585754635468280020
HUB = CHAT_HUBS[CHAT]
SECONDS = 30
PRIVATE = discord.AllowedMentions.none()
STALE = "呢個入口已失效，請返回 TFT 聊天組隊重新開選單。"
BUSY = "呢一棒有人準備開 Call，暫時唔需要再開房。"


@dataclass
class Session:
    owner: int
    previous: int = 0
    room: int = 0
    message: int = 0
    started: int = 0
    ended: int = 0
    posting: bool = False
    pending: bool = False


def destination(guild):
    if not limited_bot(guild):
        return None
    chat = guild.get_channel(CHAT)
    if (not isinstance(chat, discord.TextChannel) or chat.guild is not guild
            or chat.category_id != CHAT_CATEGORY_ID
            or not isinstance(guild.get_channel(CHAT_CATEGORY_ID), discord.CategoryChannel)):
        return None
    perms = chat.permissions_for(guild.me)
    return chat if perms.view_channel and perms.send_messages else None


def eligible(chat, member):
    if (not chat or not can_open(chat.guild, member, HUB)
            or any(chat.guild.get_role(rid) is None for rid in member._roles)):
        return False
    perms = chat.permissions_for(member)
    return perms.view_channel and perms.use_application_commands


def _name(member):
    # Never turn a nickname into links, pings, or extra lines of card text.
    if member is None:
        return "隊友"
    name = "".join(c for c in member.display_name if c.isalnum() or c in " -_")[:32].strip()
    return discord.utils.escape_markdown(name) or "隊友"


class Relay:
    def __init__(self, directory, rooms):
        self.path = directory / "qa_tft_relay.json"
        self.rooms = rooms
        self.lock = asyncio.Lock()
        self.sessions = []
        self.since = {}
        self.vacated = set()
        self.guild = None
        self.epoch = 0
        self.worker = None

    def _read(self, bot):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        if data["scope"] != [GUILD_ID, bot, CHAT, HUB] or not isinstance(data["sessions"], list):
            raise ValueError
        result, rooms, messages, used = [], set(), set(), set()
        for row in data["sessions"]:
            s = Session(**row)
            if (any(type(v) is not int or v < 0 for k, v in asdict(s).items() if k not in ("posting", "pending"))
                    or type(s.posting) is not bool or type(s.pending) is not bool or not s.owner
                    or (s.pending and not s.ended)
                    or (s.previous and (s.previous in used or not any(
                        p.room == s.previous and p.ended for p in result)))
                    or (s.room and s.room in rooms) or (s.message and s.message in messages)
                    or s.message and (not s.room or not s.started or s.posting)
                    or s.ended and not s.message):
                raise ValueError
            result.append(s)
            rooms.add(s.room)
            messages.add(s.message)
            used.add(s.previous)
        return result

    def _write(self, bot):
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise ValueError
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", delete=False) as tmp:
            try:
                json.dump(dict(scope=[GUILD_ID, bot, CHAT, HUB],
                               sessions=[asdict(s) for s in self.sessions]), tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                if os.path.exists(tmp.name):
                    os.unlink(tmp.name)

    async def save(self, guild):
        try:
            await asyncio.to_thread(self._write, guild.me.id)
        except (OSError, ValueError):
            self.pause()
            log.error("QA relay paused: cannot persist receipt")
            raise

    def pause(self):
        self.guild = None
        self.since.clear()
        self.epoch += 1

    async def ready(self, guild, current):
        async with self.lock:
            if not current() or not limited_bot(guild):
                return
            try:
                self.sessions = await asyncio.to_thread(self._read, guild.me.id)
            except (ValueError, TypeError, KeyError, OSError):
                log.error("QA relay disabled: receipt unavailable")
                return
            if current():
                self.guild = guild
                self._watch()

    def _watch(self):
        if any(s.pending or (not s.ended and not s.posting) for s in self.sessions):
            if not self.worker or self.worker.done():
                self.worker = asyncio.create_task(self._run())

    async def _run(self):
        try:
            while self.guild and any(s.pending or (not s.ended and not s.posting) for s in self.sessions):
                await asyncio.sleep(1)
                async with self.lock:
                    if self.guild:
                        await self.tick(self.guild)
        except Exception:
            self.pause()
            log.warning("QA relay paused during observation")

    async def close(self):
        self.pause()
        if self.worker:
            await self.worker

    def departed(self, member, before, after):
        if before.channel and before.channel != after.channel:
            channel = before.channel
            self.since.pop((channel.id, member.id), None)
            # Record even a sub-second empty interval while the card is live.
            if (self.guild is member.guild and not channel.voice_states and not channel.members
                    and any(s.room == channel.id and not s.ended and (s.message or s.posting)
                            for s in self.sessions)):
                self.vacated.add(channel.id)

    def ticket(self, key):
        return next((s for s in self.sessions if s.room == key and s.message), None)

    def successor(self, key):
        return next((s for s in self.sessions if s.previous == key), None)

    def _lookup(self, interaction, action, key):
        ticket = self.ticket(key)
        if not ticket or interaction.message.id != ticket.message:
            return STALE, None
        if action == "join":
            if (not ticket.ended and key not in self.vacated
                    and any(r.id == key for r in self.rooms.active(self.guild, interaction.user))):
                return f"♟️ TFT · 撳 <#{key}> 入房。", None
            return "呢場已散場、已滿或者暫時無法加入。", None
        if not ticket.ended:
            return STALE, None
        child = self.successor(key)
        if child:
            if not child.message:
                return BUSY, None
            return f"下一場嘅卡片 https://discord.com/channels/{GUILD_ID}/{CHAT}/{child.message}", None
        if action != "take":
            return STALE, None
        return ("接棒開 TFT Call？你連續入房滿 30 秒後，呢個頻道會顯示你嘅名稱。"
                "唔會通知舊隊友。", view("confirm", key, interaction.user.id))

    async def handle(self, interaction, action, key, authorized):
        await interaction.response.defer(ephemeral=True, thinking=True)
        async with self.lock:
            guild = interaction.guild
            text, buttons = STALE, None
            if self.guild is guild and authorized() and destination(guild) is interaction.channel:
                if action in ("open", "confirm"):
                    age = (discord.utils.utcnow() - interaction.message.created_at).total_seconds()
                    if 0 <= age <= 300 and (action == "confirm" or key == CHAT):
                        text = await self._open(guild, interaction.user.id,
                                                key if action == "confirm" else 0, authorized)
                else:
                    text, buttons = self._lookup(interaction, action, key)
            if not authorized():
                text, buttons = STALE, None
        await interaction.edit_original_response(content=text, view=buttons, allowed_mentions=PRIVATE)

    async def _open(self, guild, owner, previous, authorized):
        epoch = self.epoch
        chat = destination(guild)

        def allowed():
            return (self.guild is guild and epoch == self.epoch and chat is not None
                    and destination(guild) is chat and authorized())

        if previous:
            parent = self.ticket(previous)
            if not parent or not parent.ended:
                return STALE
            if self.successor(previous):
                return BUSY
        if not allowed() or self.rooms.reserved(guild, owner):
            return "請先確認你嘅遊戲權限，或者等上一間空房收回（約 120 秒）。"
        s = Session(owner, previous)
        self.sessions.append(s)
        await self.save(guild)  # Claim before any REST request. Unknown outcomes stay reserved.
        try:
            if not allowed():
                return STALE
            room = await self.rooms.open_from_chat(guild.get_member(owner), HUB, allowed, fresh=True)
            if room is not None:
                s.room = room.id
                await self.save(guild)
                if (allowed() and self.rooms.owned(guild, owner, HUB) is room
                        and (not room.user_limit or len(room.voice_states) < room.user_limit
                             or owner in room.voice_states)):
                    return f"♟️ TFT 開好喇，撳 <#{room.id}> 入房。留滿 30 秒先出卡，空房 120 秒收回。"
            elif not self.rooms.reserved(guild, owner):
                self.sessions.remove(s)
                await self.save(guild)
            return "未能確認新房，請稍後查看「進行中」。"
        finally:
            self._watch()

    async def tick(self, guild):
        epoch = self.epoch
        for s in tuple(self.sessions):
            if self.guild is not guild or self.epoch != epoch:
                return
            if s.pending:
                if destination(guild):
                    child = self.successor(s.room)
                    await self._edit(guild, s, epoch, child if child and child.message else None)
                continue
            if s.ended or s.posting:
                continue
            voice = self.rooms.owned(guild, s.owner, HUB)
            exact = voice and voice.id == s.room
            gone = not self.rooms.reserved(guild, s.owner) or (voice and s.room and not exact)
            slot = (s.room, s.owner)
            if s.message:
                if gone or (exact and (s.room in self.vacated or not voice.voice_states and not voice.members)):
                    await self._finish(guild, s, epoch)
                continue
            if gone:
                self.since.pop(slot, None)
                self.sessions.remove(s)
                await self.save(guild)
                continue
            member = guild.get_member(s.owner)
            chat = destination(guild)
            if not exact or s.owner not in voice.voice_states or not eligible(chat, member):
                self.since.pop(slot, None)
                continue
            start = self.since.setdefault(slot, time.monotonic())
            if time.monotonic() - start < SECONDS:
                continue

            def present():
                return (self.guild is guild and epoch == self.epoch and destination(guild) is chat
                        and self.rooms.owned(guild, s.owner, HUB) is voice and eligible(chat, member)
                        and s.owner in voice.voice_states and self.since.get(slot) == start)

            s.posting = True  # After an ambiguous POST never publish a second card.
            s.started = int(time.time())
            await self.save(guild)
            if not present():
                self.vacated.discard(s.room)
                s.posting = False
                await self.save(guild)
                continue
            try:
                with single_write("POST", f"/channels/{CHAT}/messages", present):
                    msg = await chat.send(
                        f"🟢 **TFT · 進行中**\n開房人　{_name(member)}　·　<t:{s.started}:t> 開始",
                        view=view("join", s.room), allowed_mentions=PRIVATE, silent=True)
            except (UnsafeWrite, discord.HTTPException, OSError):
                log.warning("QA relay posting unconfirmed; automatic retry disabled")
                continue
            if msg.channel.id != CHAT or msg.author.id != guild.me.id or msg.id <= 0:
                continue
            s.message = msg.id
            s.posting = False
            self.since.pop(slot, None)
            parent = self.ticket(s.previous)
            if parent:
                parent.pending = True
            await self.save(guild)
            if parent and self.guild is guild and epoch == self.epoch:
                await self._edit(guild, parent, epoch, s)

    async def _finish(self, guild, s, epoch):
        self.vacated.discard(s.room)
        s.ended = max(int(time.time()), s.started)
        s.pending = True
        await self.save(guild)
        await self._edit(guild, s, epoch, None)

    async def _edit(self, guild, ticket, epoch, child):
        chat = destination(guild)
        if not chat or not ticket or not ticket.pending or self.guild is not guild or epoch != self.epoch:
            return

        def safe_name(uid):
            member = guild.get_member(uid)
            return _name(member) if eligible(chat, member) else "隊友"

        host = safe_name(ticket.owner)
        successor = safe_name(child.owner) if child else None

        def current():
            return (self.guild is guild and epoch == self.epoch and destination(guild) is chat
                    and self.ticket(ticket.room) is ticket and host == safe_name(ticket.owner)
                    and (not child or successor == safe_name(child.owner)))

        # No write attempted while the channel is unavailable. Once handed to
        # transport, never replay an ambiguous edit, even across a restart.
        ticket.pending = False
        await self.save(guild)
        if not current():
            ticket.pending = True
            await self.save(guild)
            return
        slot = "等你接棒" if not child else f"{successor} 接咗棒！"
        content = (f"🎟️ **本局紀念票 · 已結束**\n♟️ TFT　·　{host} 開 Call\n"
                   f"<t:{ticket.started}:t> – <t:{ticket.ended}:t>\n\n🔥 **下一棒**　{slot}")
        try:
            with single_write("PATCH", f"/channels/{CHAT}/messages/{ticket.message}", current):
                await chat.get_partial_message(ticket.message).edit(
                    content=content, view=view("follow" if child else "take", ticket.room),
                    allowed_mentions=PRIVATE)
        except (UnsafeWrite, discord.HTTPException, OSError):
            log.warning("QA relay edit unconfirmed; retaining original receipt")
