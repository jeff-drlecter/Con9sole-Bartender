from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter

import discord
from discord import StageChannel, TextChannel, VoiceChannel
from discord.abc import Messageable
from discord.ext import commands

from core.twitch_irc import ChatMessage, TwitchIRC, clean_text, normalize_login

log = logging.getLogger("twitch-relay")

BOT_OAUTH = os.getenv("TWITCH_BOT_OAUTH", "").strip()

try:
    RELAY_CONFIG = json.loads(os.getenv("TWITCH_RELAY_CONFIG", "[]"))
    if not isinstance(RELAY_CONFIG, list):
        raise ValueError
except ValueError:
    log.error("TWITCH_RELAY_CONFIG must contain a JSON array")
    RELAY_CONFIG = []

TAG_TWITCH = "[Twitch]"
TAG_DISCORD = "[Discord]"

_recent_td: dict[tuple[int, str], float] = {}
_recent_tw_ids: dict[str, float] = {}
DEDUP_TD_TTL = 8.0
DEDUP_TW_TTL = 8.0


def split_payload(text: str, byte_limit: int = 400) -> list[str]:
    chunks, current, size = [], [], 0
    for character in text:
        width = len(character.encode("utf-8"))
        if current and size + width > byte_limit:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(character)
        size += width
    if current:
        chunks.append("".join(current))
    return chunks


def _norm_text(text: str) -> str:
    for invisible in "\u200b\u200c\u200d\u2060\ufeff\u2061\u2062\u2063\u2064":
        text = text.replace(invisible, "")
    return " ".join(part for part in text.replace("\u3000", " ").strip().split(" ") if part)


def _seen_recent(cache: dict, key, ttl: float, received_at: float) -> bool:
    # The FIFO may spend longer than the dedup window in a single Discord send.
    for previous, expiry in list(cache.items()):
        if expiry <= received_at:
            cache.pop(previous)
    if key in cache:
        return True
    cache[key] = received_at + ttl
    return False


class TwitchRelay(commands.Cog):
    """Relay between configured Twitch and Discord channels."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        pairs: set[tuple[str, int]] = set()
        for index, entry in enumerate(RELAY_CONFIG, start=1):
            try:
                raw_channel = entry["twitch_channel"]
                discord_id = entry["discord_channel_id"]
                if isinstance(discord_id, str):
                    discord_id = discord_id.strip()
                    if not discord_id.isascii() or not discord_id.isdecimal():
                        raise ValueError
                    discord_id = int(discord_id)
                if not isinstance(raw_channel, str) or type(discord_id) is not int or discord_id <= 0:
                    raise ValueError
                twitch_channel = normalize_login(raw_channel.strip())
                if not twitch_channel:
                    raise ValueError
            except (KeyError, TypeError, ValueError):
                log.warning("Twitch relay mapping %d is invalid", index)
                continue
            pairs.add((twitch_channel, discord_id))

        twitch_counts = Counter(channel for channel, _ in pairs)
        discord_counts = Counter(channel_id for _, channel_id in pairs)
        self.d2t_map: dict[int, str] = {}
        self.t2d_map: dict[str, int] = {}
        for twitch_channel, discord_id in pairs:
            if twitch_counts[twitch_channel] != 1 or discord_counts[discord_id] != 1:
                log.warning("Twitch relay mapping is ambiguous")
                continue
            self.d2t_map[discord_id] = twitch_channel
            self.t2d_map[twitch_channel] = discord_id

        self.twitch = TwitchIRC(BOT_OAUTH, list(self.t2d_map), self._twitch_to_discord)

    async def cog_load(self) -> None:
        self.twitch.start()

    async def cog_unload(self) -> None:
        await self.twitch.close()

    async def _twitch_to_discord(self, message: ChatMessage) -> None:
        text = _norm_text(message.content)
        if text.startswith(TAG_DISCORD):
            return
        discord_id = self.t2d_map.get(message.channel)
        if discord_id is None:
            return

        event = message.message_id or f"{message.channel}:{message.login}:{text}"
        if _seen_recent(_recent_tw_ids, event, DEDUP_TW_TTL, message.received_at):
            return
        destination = await _safe_get_messageable_channel(self.bot, discord_id)
        if destination is None:
            _recent_tw_ids.pop(event, None)
            log.warning("Twitch relay Discord destination unavailable")
            return

        content = f"{TAG_TWITCH} {message.display_name}: {text}"
        if _seen_recent(_recent_td, (discord_id, content), DEDUP_TD_TTL, message.received_at):
            return

        # A failed request can have been accepted by Discord. Keep dedup
        # records so a repeated Twitch event cannot replay a partial send.
        try:
            for chunk in split_payload(content, 1800):
                await destination.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        finally:
            if message.message_id:
                _recent_tw_ids[event] = time.monotonic() + DEDUP_TW_TTL

    @commands.Cog.listener("on_message")
    async def _discord_to_twitch(self, message: discord.Message) -> None:
        if message.author.bot or not message.guild or not message.content:
            return
        channel = self.d2t_map.get(message.channel.id)
        if not channel:
            return

        text = _norm_text(clean_text(message.content))
        if not text or text.startswith(TAG_TWITCH):
            return

        prefix = f"{TAG_DISCORD} {clean_text(message.author.name)}: "
        chunks = split_payload(text, max(1, 400 - len(prefix.encode("utf-8"))))
        await self.twitch.send(channel, [prefix + chunk for chunk in chunks])


async def _safe_get_messageable_channel(bot: commands.Bot, channel_id: int) -> Messageable | None:
    channel = bot.get_channel(channel_id)
    if isinstance(channel, (TextChannel, VoiceChannel, StageChannel, Messageable)):
        return channel
    try:
        channel = await bot.fetch_channel(channel_id)
        if isinstance(channel, (TextChannel, VoiceChannel, StageChannel, Messageable)):
            return channel
    except (discord.DiscordException, OSError):
        log.debug("Could not fetch Twitch relay Discord destination")
    return None


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(TwitchRelay(bot))
