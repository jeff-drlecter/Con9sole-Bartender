"""Only native Discord Town Hall announcements in the existing information channel."""
import re
import time

import discord

import config
from core.automatic_updates import Notice
from core.fc27_publication import ReviewError
from core.gta_translation import DISCORD_INFO, LOCAL_LINK, english_prose, source_text


TOWN_HALL = 169256939211980800
# Source channel -> existing Discord Follow integration. Fail closed on re-follow.
FEEDS = {
    889960284020699156: 1426666957607800942,  # discord-updates
    889949624218042420: 1426667116290900139,  # product-announcements
    1337485085737484360: 1426667035324059770,  # gaming-collabs
}


def visible_text(components):
    for part in components:
        if isinstance(part, discord.TextDisplay):
            yield part.content
        elif isinstance(part, (discord.Container, discord.SectionComponent)):
            if not getattr(part, "spoiler", False):
                yield from visible_text(part.children)


# Match whole links first so a path or query containing @here stays intact.
LINK_OR_DECORATION = re.compile(LOCAL_LINK.pattern + r"|<a?:\w+:\d+>|(?<!\w)@(?:everyone|here)\b", re.I)
HAN = re.compile(r"[\u3400-\u9fff]")


def body(msg):
    text = source_text(msg, extra=visible_text(getattr(msg, "components", ())), rich_only=True)
    return LINK_OR_DECORATION.sub(lambda m: m[0] if m[1] else "", text).strip()


def notice(msg, now):
    ref = msg.reference
    if (not msg.guild or msg.guild.id != config.GUILD_ID or msg.channel.id != DISCORD_INFO
            or msg.type != discord.MessageType.default or not msg.flags.is_crossposted
            or msg.flags.source_message_deleted or not msg.webhook_id or not ref
            or ref.guild_id != TOWN_HALL or FEEDS.get(ref.channel_id) != msg.webhook_id
            or type(ref.message_id) is not int or not 0 < ref.message_id < 2**64):
        return None
    source = ref.message_id
    published = discord.utils.snowflake_time(source).timestamp()
    if published > now + 60:
        return None
    text = body(msg)
    # Skip mixed-language announcements rather than retranslate local copy
    # containing English product names. Ignore Han characters inside URLs.
    if HAN.search(LOCAL_LINK.sub("", text)) or not english_prose(text):
        return None
    return Notice(DISCORD_INFO, (f"follow:{source}",), "Discord Town Hall", "", msg.jump_url,
                  published, text, source, "english")


async def original(channel, item, parent, since):
    """Check both before translation and immediately before claiming the silent reply."""
    if not parent or not item.follow_source or item.follow_kind != "english" or not item.body:
        raise ReviewError("Missing Discord Follow source")
    found = None
    related = set()
    replies = set()
    count = 0
    async for msg in channel.history(limit=1001, after=since):
        count += 1
        if count > 1000:
            raise ReviewError("Incomplete Discord history")
        if not msg.reference:
            continue
        if msg.type == discord.MessageType.reply:
            if HAN.search(body(msg)):
                replies.add(msg.reference.message_id)
            continue
        if msg.reference.message_id != item.follow_source or not msg.flags.is_crossposted:
            continue
        related.add(msg.id)
        if msg.flags.has_thread:
            raise ReviewError("Existing Discord discussion")
        if msg.id == parent:
            fresh = notice(msg, time.time())
            if not fresh or fresh.body != item.body or fresh.url != item.url:
                raise ReviewError("Discord source changed")
            found = msg
    if not found or replies & related:
        raise ReviewError("Missing Discord original or existing translation")
    return found
