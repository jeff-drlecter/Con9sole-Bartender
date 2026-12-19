"""Translate followed announcements in the club's game-specific update channels."""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sqlite3
import time
from types import SimpleNamespace

import aiohttp
import discord
from discord.ext import commands, tasks

import config
from core.gta_translation import (
    APEX_CHANNEL_ID, FC_CHANNEL_ID, FOLLOW_CHANNELS, GTA_CHANNEL_ID, OFFICIAL_UPDATE_CHANNELS, Job, TranslationLimit, TranslationQueue,
    english_prose, source_text, translation_input,
)
from core import apex_updates, reviewed_games
from core.automatic_receipts import AutomaticReceipts
from core.automatic_updates import DESTINATIONS
from core import fc_news
from features import automatic_updates
from core.fc27_publication import VERSION, mentioned_versions
from core.storage_paths import DATA_DIR

log = logging.getLogger(__name__)
SCRIPT_URL = re.compile(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec")
RESULT_URL = re.compile(r"https://script\.googleusercontent\.com/macros/echo\?[^#\s]+")


async def translate(session: aiohttp.ClientSession, url: str, token: str, text: str,
                    *, channel_id: int = GTA_CHANNEL_ID) -> str:
    source, replacements = translation_input(text, channel_id)
    async with session.post(url, json={"text": source, "token": token},
                            allow_redirects=False) as response:
        if response.status in (302, 303):
            location = response.headers.get("Location", "")
            if not RESULT_URL.fullmatch(location):
                raise ValueError("Unexpected Apps Script result location")
            # ContentService redirects to a one-use result URL. No POST body or credentials on GET.
            async with session.get(location, allow_redirects=False) as output:
                if output.status != 200:
                    raise ValueError("Apps Script result unavailable")
                result = await output.json()
        elif response.status == 200:
            result = await response.json()
        else:
            response.raise_for_status()
            raise ValueError("Unexpected Apps Script response")
    if not isinstance(result, dict):
        raise ValueError("Unexpected Apps Script result")
    if result.get("error") in ("daily_limit", "month_full"):
        raise TranslationLimit(result["error"])
    translated = result.get("translation")
    if not isinstance(translated, str) or not translated.strip():
        raise ValueError("Apps Script returned no translation")
    if replacements:
        if any(translated.count(marker) != source.count(marker) for marker in replacements):
            raise ValueError("Apps Script changed a protected translation marker")
        # One pass: literal text in one original URL cannot expand into another URL.
        translated = re.sub("|".join(replacements), lambda m: replacements[m[0]], translated)
    return translated


async def reply_with_translation(channel, job: Job):
    heading = "**繁體中文｜自動翻譯** · [Google Translate](https://translate.google.com/)"
    content = f"{heading}\n{job.text}"
    reference = discord.MessageReference(message_id=job.message_id, channel_id=job.channel_id,
                                         guild_id=channel.guild.id, fail_if_not_exists=True)
    options = dict(reference=reference, mention_author=False, allowed_mentions=discord.AllowedMentions.none(), silent=True,
                   suppress_embeds=True, nonce=job.message_id)
    if len(content.encode("utf-16-le")) <= 4000:
        return await channel.send(content, **options)
    else:
        with io.BytesIO(job.text.encode("utf-8")) as data:
            game = FOLLOW_CHANNELS[job.channel_id]
            return await channel.send(heading, file=discord.File(data, filename=f"{game}-繁中翻譯.txt"), **options)


class GTATranslation(commands.Cog):
    def __init__(self, bot, store, session, url, token):
        self.bot = bot
        self.store = store
        self.session = session
        self.url = url
        self.token = token
        self.tft_english_links = {}
        self.automatic = None
        self.wwm_intake_lock = asyncio.Lock()

    async def cog_load(self):
        if self.automatic is not None:
            self.poll_publishers.start()
            self.publish_notices.start()
        else:
            self.process.start()

    async def translate_reviewed(self, text, *, channel_id):
        return await translate(self.session, self.url, self.token, text, channel_id=channel_id)

    async def cog_unload(self):
        self.process.cancel()
        self.poll_publishers.cancel()
        self.publish_notices.cancel()
        await self.session.close()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if (message.guild is None or message.guild.id != config.GUILD_ID
                or message.channel.id not in FOLLOW_CHANNELS or not message.webhook_id
                or not message.flags.is_crossposted or message.type != discord.MessageType.default):
            return
        if self.automatic is not None:
            now = time.time()
            item = automatic_updates.from_follow(message, now)
            if item is not None:
                if item.channel == DESTINATIONS[automatic_updates.HMT]:
                    # A cached edit can arrive while the initial receipt is still being written.
                    async with self.wwm_intake_lock:
                        await asyncio.to_thread(self.automatic.observe, item, message.id, now=now)
                else:
                    await asyncio.to_thread(self.automatic.observe, item, message.id, now=now)
            return
        if message.channel.id not in OFFICIAL_UPDATE_CHANNELS:
            return  # No legacy fallback for Town Hall.
        body = source_text(message)
        channel_id = message.channel.id
        text = "\n".join([body, message.content or "", *(e.url or "" for e in message.embeds)])
        keys = set()
        if channel_id == FC_CHANNEL_ID:
            versions = mentioned_versions(text)
            if len(versions) == 1:
                keys = versions
        elif channel_id == APEX_CHANNEL_ID:
            keys = apex_updates.relay_keys(text, VERSION)
        else:
            name = OFFICIAL_UPDATE_CHANNELS[channel_id]
            titles = [e.title for e in message.embeds if e.title]
            titles.extend((message.content or "").splitlines()[:1])
            groups = [found for game, route in reviewed_games.ROUTES.items() if route.channel == name
                      and (found := reviewed_games.relay_keys(game, text, titles))]
            if len(groups) == 1:
                keys = groups[0]
            else:
                keys = set()
        if body or keys:
            origin = message.reference.message_id if message.reference else None
            await asyncio.to_thread(self.store.add, message.id, origin or message.id, body,
                                    channel_id=channel_id, review_keys=tuple(keys))

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Discord can attach a link preview after the initial Follow event.
        if self.automatic is None or after.channel.id != DESTINATIONS[automatic_updates.HMT]:
            return
        now = time.time()
        if (before.id != after.id or before.channel.id != after.channel.id
                or not before.guild or not after.guild or before.guild.id != config.GUILD_ID
                or after.guild.id != config.GUILD_ID or before.webhook_id != after.webhook_id
                or not automatic_updates.native(before) or not automatic_updates.native(after)
                or before.flags.has_thread or after.flags.has_thread
                or getattr(before, "edited_at", None) or getattr(after, "edited_at", None)
                or before.content != after.content or before.embeds or not after.embeds
                or not 0 <= now - after.created_at.timestamp() < 600):
            return
        links = set(automatic_updates.message_links(before))
        for embed in after.embeds:
            if (embed.type not in ("link", "video", "article") or embed.url not in links
                    or not english_prose(source_text(SimpleNamespace(content="", embeds=[embed])))):
                return
        previous = automatic_updates.from_follow(before, now)
        updated = automatic_updates.from_follow(after, now)
        if (previous and updated and (previous.follow_kind == "english" or not source_text(before))
                and updated.follow_kind == "english" and previous.keys == updated.keys
                and previous.body != updated.body):
            async with self.wwm_intake_lock:
                await asyncio.to_thread(self.automatic.refresh_wwm_preview, previous, updated, after.id)

    async def process_job(self, job):
        if job.channel_id not in OFFICIAL_UPDATE_CHANNELS:
            raise ValueError("Unknown official update channel")
        if job.stage == "translate":
            try:
                translated = await translate(self.session, self.url, self.token, job.text, channel_id=job.channel_id)
            except TranslationLimit as exc:
                await asyncio.to_thread(self.store.defer_quota, job, str(exc), time.time())
                return
            await asyncio.to_thread(self.store.advance, job, "deliver", translated)
            return
        channel = self.bot.get_channel(job.channel_id)
        if channel is None or channel.id != job.channel_id or channel.guild.id != config.GUILD_ID:
            raise RuntimeError("Configured official update channel unavailable")
        # Discord may have accepted a timed-out send. Claim it durably before posting;
        # do not auto-send an ambiguous result, even after a restart.
        if not await asyncio.to_thread(self.store.start_posting, job):
            return
        try:
            await reply_with_translation(channel, job)
        except discord.HTTPException as exc:
            if 400 <= exc.status < 500:
                await asyncio.to_thread(self.store.rejected, job)
            raise
        await asyncio.to_thread(self.store.sent, job.message_id)

    @tasks.loop(hours=1)
    async def poll_publishers(self):
        sources = (automatic_updates.TFT_EN_INDEX, *DESTINATIONS, fc_news.RSS)
        # Only use verified articles from this poll. A failed index must not reuse old links.
        self.tft_english_links = {}
        failed = 0
        for name in sources:
            try:
                items = await automatic_updates.fetch(self.session, name, self.automatic)
                now = time.time()
                if name == automatic_updates.TFT_EN_INDEX:
                    self.tft_english_links = automatic_updates.tft_english_links(items, now)
                for item in items:
                    if item.published <= now:
                        await asyncio.to_thread(self.automatic.observe, item, now=now)
            except (aiohttp.ClientError, OSError, ValueError, KeyError, TypeError, OverflowError,
                    RecursionError, sqlite3.Error) as exc:
                failed += 1
                source = "FC Game Info Hub" if name == fc_news.RSS else name
                log.warning("Official update poll failed game=%s error=%s", source, type(exc).__name__)
        log.info("Official update poll complete sources=%d failed=%d", len(sources), failed)

    @tasks.loop(minutes=1)
    async def publish_notices(self):
        for _ in range(8):
            job = None
            try:
                job = await asyncio.to_thread(self.automatic.next, time.time())
                if job is None:
                    return
                await automatic_updates.deliver(self, job)
            except (aiohttp.ClientError, TimeoutError, discord.DiscordException, ValueError, RuntimeError,
                    sqlite3.Error, TranslationLimit) as exc:
                log.warning("Official recap unavailable job=%s error=%s", job[0] if job else None, type(exc).__name__)
                if job is None:
                    return

    @poll_publishers.before_loop
    @publish_notices.before_loop
    async def before_automatic(self):
        await self.bot.wait_until_ready()

    @tasks.loop(seconds=10)
    async def process(self):
        for _ in range(8):
            job = None
            try:
                job = await asyncio.to_thread(self.store.claim, time.time())
                if job is None:
                    return
                await self.process_job(job)
            except (aiohttp.ClientError, TimeoutError, discord.DiscordException, ValueError,
                    KeyError, IndexError, TypeError, RuntimeError, sqlite3.Error) as exc:
                # Never log Google headers, a response body or source content.
                log.warning("Game translation issue channel=%s message=%s stage=%s attempt=%s error=%s status=%s",
                            job.channel_id if job else None, job.message_id if job else None, job.stage if job else "claim",
                            job.attempt if job else None, type(exc).__name__, getattr(exc, "status", None))
                return

    @process.before_loop
    async def before_process(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    url = os.getenv("GTA_TRANSLATION_SCRIPT_URL")
    token = os.getenv("GTA_TRANSLATION_TOKEN")
    if url or token:
        if not SCRIPT_URL.fullmatch(url or "") or not re.fullmatch(r"[a-f0-9]{64}", token or ""):
            raise ValueError("Incomplete or invalid GTA Apps Script configuration")
        store = await asyncio.to_thread(TranslationQueue, DATA_DIR / "gta_translation.sqlite3",
                                        paused_follow_channels=(FC_CHANNEL_ID, APEX_CHANNEL_ID))
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=90))
        try:
            cog = GTATranslation(bot, store, session, url, token)
            if os.getenv("AUTOMATIC_OFFICIAL_UPDATES") == "1":
                cog.automatic = await asyncio.to_thread(AutomaticReceipts, store.path, time.time())
            await bot.add_cog(cog)
        except BaseException:
            await session.close()
            raise
