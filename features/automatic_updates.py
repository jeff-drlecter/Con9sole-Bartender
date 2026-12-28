"""Bot-authored release recaps. Only fixed public publisher endpoints and configured game channels."""
import asyncio
from dataclasses import replace
from datetime import datetime
import re
import time

import aiohttp
import discord

import config
from core import fc_news
from core.automatic_updates import (
    HMT_ARCHIVE,
    RIOT,
    riot_chinese, TFT, TFT_INDEX, TFT_EN_INDEX, tft_notices, ea_notices, APPS, HMT, HMT_URL, STEAM_NEWS, UPDATE, Notice, current_article, dated_keys, excerpt, hmt_notices, identities, steam_notices,
)
from core.fc27_publication import BOT_ID, ReviewError
from core.gta_translation import DISCORD_INFO, FOLLOW_CHANNELS, HONG_KONG, OFFICIAL_UPDATE_CHANNELS, LOCAL_LINK, english_prose, source_text
from features import discord_town_hall
from features.fc27_publisher import message_text


async def fetch(session, name, store):
    ea = name == fc_news.RSS
    url = fc_news.RSS if ea else TFT_EN_INDEX if name == TFT_EN_INDEX else TFT_INDEX if name == TFT else HMT_URL if name == HMT else STEAM_NEWS
    params = None if ea or name in (HMT, TFT, TFT_EN_INDEX) else {"appid": str(APPS[name]), "count": "50",
                                       "feeds": "steam_community_announcements", "maxlength": "0"}
    async with session.get(url, params=params, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=20)) as response:
        if response.status != 200:
            raise ValueError(f"publisher HTTP {response.status}")
        body = bytearray()
        async for block in response.content.iter_chunked(32768):
            body.extend(block)
            if len(body) > 2_000_000:
                raise ValueError("Oversized publisher index")
    if name == TFT_EN_INDEX:
        return tft_notices(body, "en-us")
    if name == TFT:
        return tft_notices(body)
    if ea:
        return [item for item in ea_notices(body) if item.published > store.fc_started
                and not await asyncio.to_thread(store.seen, item.channel,
                                               "fc27:hub:" + item.url.rsplit("/", 1)[1])]
    if name == HMT:
        return hmt_notices(body)
    items = steam_notices(name, body)
    fresh = []
    for item in items:
        if name == fc_news.GAME and fc_news.eligible(item.title) and item.published <= store.fc_started:
            continue
        identity = next(k for k in item.keys if k.startswith("steam:feed:"))
        if await asyncio.to_thread(store.seen, item.channel, identity):
            continue
        if item.published <= store.started:
            fresh.append(item)
            continue
        # News gids differ from announcement IDs. Only accept Steam's own redirect to this game.
        async with session.head(item.url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10)) as redirect:
            target = redirect.headers.get("Location", "")
            match = re.fullmatch(rf"https://steamcommunity\.com/(?:ogg|app|games)/{APPS[name]}/announcements/detail/(\d+)/?", target)
            if redirect.status in (301, 302, 303, 307, 308) and match:
                url = f"https://store.steampowered.com/news/app/{APPS[name]}/view/{match[1]}"
                keys = set(item.keys) | set(identities(name, item.title, url))
                fresh.append(replace(item, url=url, keys=tuple(sorted(k for k in keys if k in item.keys or not k.startswith("auto:")))))
            else:
                raise ValueError("Unverified Steam announcement redirect")
    return fresh


def tft_english_links(items, now):
    """Keep only unambiguous, published URLs from the existing English index."""
    by_patch = {}
    for item in items:
        if item.published <= now and item.url.startswith(RIOT + "/en-us/"):
            url = current_article(TFT, item.title, item.url)
            if url:
                patch = identities(TFT, item.title, url)
                by_patch.setdefault(patch, set()).add(url)
    return {patch: next(iter(urls)) for patch, urls in by_patch.items() if len(urls) == 1}


def native(msg):
    return bool(msg.webhook_id and msg.flags.is_crossposted and msg.type == discord.MessageType.default)


def visible_links(text):
    """Non-historical links from the already normalised visible payload."""
    links = []
    for line in text.splitlines():
        label = LOCAL_LINK.sub("", line)
        if re.search(r"\b(?:previous|older?|earlier|historical|comparison|archive|introduced in)\b|先前|舊版|歷史|比較", label, re.I):
            continue
        links.extend(match[1] for match in LOCAL_LINK.finditer(line))
    return links


def message_links(msg):
    links = [e.url for e in msg.embeds if e.url]
    links.extend(visible_links(source_text(msg)))
    # Pure-link source_text is deliberately empty (not translatable).
    links.extend(line.strip(" <>") for line in (msg.content or "").splitlines()
                 if re.fullmatch(r"<?https://[^\s<>]+>?", line.strip()))
    return links


def canonical_links(name, links):
    return {source for link in links if (source := current_article(name, "", link))}


def archived_hmt_follow(msg):
    # Keep unknown links in the set so a mixed roundup remains eligible.
    links = {current_article(HMT, "", link) for link in message_links(msg)}
    return bool(links) and links <= HMT_ARCHIVE


def describe(msg, name):
    text = message_text(msg)
    titles = [e.title for e in msg.embeds if e.title]
    first_line = next((line.strip(" #*") for line in source_text(msg).splitlines()
                       if line.strip(" #*") and not re.fullmatch(r"<?https?://[^\s<>]+>?|@(?:everyone|here)", line.strip())), "")
    title = next((t for t in titles if t and "://" not in t), first_line)
    # A unique official article is evidence regardless of its label language.
    # Keep all non-historical links in the conflict set, including unknown URLs.
    links = {current_article(name, title, link) or link for link in message_links(msg)}
    link = next(iter(links)) if len(links) == 1 else ""
    if (name == TFT and len(links) == 2 and not native(msg)
            and title == f"{TFT}｜Con9sole 繁中整理"):
        # Retain the original single-source patch key if only history survives.
        # Never fold arbitrary multi-link announcements into one release.
        zh = next((u for u in links if u.startswith(RIOT + "/zh-tw/")), "")
        en = next((u for u in links if u.startswith(RIOT + "/en-us/")), "")
        if (current_article(TFT, title, zh) and current_article(TFT, title, en)
                and identities(TFT, title, zh) == identities(TFT, title, en)
                and text.endswith(f"官方來源：<{zh}>\n英文原文：<{en}>")):
            link = zh
    source = current_article(name, title, link)
    stamp = msg.created_at.timestamp()
    original = getattr(msg.reference, "message_id", None)
    if native(msg) and type(original) is int and original > 0:
        stamp = discord.utils.snowflake_time(original).timestamp()
    keys = dated_keys(identities(name, title, source), stamp)
    if native(msg):
        # A headline/date is not an origin identity: recurring announcements can
        # share both. Associate websites only through article or release evidence.
        keys = {key for key in keys if not key.startswith("auto:")}
    return text, [title] if title else [], set(keys), source


def from_follow(msg, now):
    if msg.channel.id == DISCORD_INFO:
        return discord_town_hall.notice(msg, now)
    if not native(msg) or msg.channel.id not in OFFICIAL_UPDATE_CHANNELS:
        return None
    name = OFFICIAL_UPDATE_CHANNELS[msg.channel.id]
    text, titles, keys, source = describe(msg, name)
    original = getattr(msg.reference, "message_id", None)
    if type(original) is not int or original <= 0:
        return None
    published = discord.utils.snowflake_time(original).timestamp()
    if published > now + 60:
        return None
    # Every native announcement gets an origin receipt, including promotional
    # English prose without a recognised patch URL. No historical article fetch.
    keys.add("follow:" + str(original))
    body = source_text(msg)
    kind = "english" if english_prose(body) else "chinese" if re.search(r"[\u3400-\u9fff]", body) else "source_only"
    if name == HMT and not source and archived_hmt_follow(msg):
        kind = "archived"
    if kind != "english":
        body = ""
    title = next((t for t in titles if "://" not in t and len(t) <= 180), name + " official notice")
    return Notice(msg.channel.id, tuple(sorted(keys)), title, "", source or msg.jump_url,
                  published, body, original, kind)


PROMOTION = re.compile(r"teaser|preview|sneak peek|steam awards|vote for|giveaway|contest|"
                       r"tournament|soundtrack|fan art|livestream|coming soon|trailer|showcase|player stories|meetup|party|前瞻|預告|倒數|抽獎|活動預覽", re.I)
HMT_RELEASE = re.compile(r"\b(?:patch|hotfix|update|fix(?:es|ed)?|maintenance|downtime|resolved?|issues?)\b|修復|修正|維護|更新", re.I)


def unrelated_promotion(titles):
    return any(PROMOTION.search(t) for t in titles) and not any(UPDATE.search(t) for t in titles)


def hmt_release_candidate(titles, text):
    # A reveal trailer can discuss the next "update" without being patch notes.
    # Do not turn a clear promotional headline into a release based on its body.
    heading = " ".join(titles)
    if PROMOTION.search(heading) and not re.search(r"patch notes|hotfix|fixes|maintenance|修復|修正|維護|更新公告", heading, re.I):
        return False
    return bool(HMT_RELEASE.search(text))


def distinct_hmt_notice(item, recap, article):
    """Disambiguate two dated Follow formats, never grant a new delivery identity."""
    if (getattr(getattr(recap, "author", None), "id", None) != BOT_ID
            or recap.webhook_id or recap.embeds or not article or not article.endswith("update.html")
            or not item.follow_source or "://" in item.body):
        return False
    # The website card's publication date is not the date of the update.
    lines = recap.content.splitlines()
    if (len(lines) < 4 or lines[0] != "**Where Winds Meet｜Con9sole 繁中整理**"
            or lines[-1] != f"官方來源：<{article}>" or recap.content.count("://") != 1
            or not re.fullmatch(r"\d\d/\d\d/\d{4} · 來源發布日期", lines[1])):
        return False
    days = re.findall(r"(\d{1,2})月(\d{1,2})日", recap.content)
    if (len(set(days)) != 1 or not re.search(r"\d+月\d+日\s*\d+\.\d+\s*版本內容一覽", lines[2])
            or re.search(r"PlayStation|\bPS[45]|主機|專屬補丁|外觀|套裝|抽取|抽獎|時裝|draw set", recap.content, re.I)):
        return False
    month, day = map(int, days[0])
    if not article.endswith(f"/{month:02}{day:02}update.html"):
        return False
    # Only a launch/start clause counts. An expiry, generic patch or mixed notice
    # cannot resolve the ambiguity. Keep the ordinary hold across year boundaries.
    body = re.sub(r"(?im)^[# >]*Update (?:Details[ \t]*$|Type:)", "", item.body.replace("*", ""))
    when = r"(?P<date>[A-Za-z]{3,9} \d{1,2})"
    draw = re.search(r"\bNew Draw Set \[(?P<subject>[^]\n]+)\] will be available after the " + when + r" update\b", body, re.I)
    console = re.search(r"\bThe (?P<subject>[A-Za-z ]{1,40}) update will officially launch on " + when + r"\.", body, re.I)
    launch_clause = draw or console
    if not launch_clause or len(re.findall(r"\bupdate\b", body, re.I)) != 1:
        return False
    if console and not ("dedicated PlayStation patch" in body and "All PlayStation players" in body):
        return False
    suffix = body[launch_clause.end():]
    if draw:
        suffix = re.sub(r"^ until [A-Za-z]{3,9} \d{1,2}(?:, \d{4})?", "", suffix, flags=re.I)
    # The variable topic inside the launch clause can itself name another
    # platform or maintenance. Only discard the fixed wording and date.
    rest = " ".join((body[:launch_clause.start()], launch_clause["subject"], suffix))
    # Strip only the expected platform/size labels. Any remaining release
    # signal or date could refer back to the edition already covered.
    if console:
        rest = rest.replace("dedicated PlayStation patch", "", 1)
        rest = re.sub(r"\bPatch Size:\s*(?:Approximately\s+)?\d+(?:\.\d+)?\s*[MG]B\b", "", rest, flags=re.I)
        if re.search(r"\bdraw set\b", rest, re.I):
            return False
    elif re.search(r"\b(?:PlayStation|PS[45])\b", rest, re.I):
        return False
    if (HMT_RELEASE.search(rest)
            or re.search(r"\b(?:Xbox|PC|Steam|Android|iOS|mobile|Nintendo|version|edition)\b|"
                         r"\b(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
                         r"Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\b|"
                         r"\d[./-]\d", rest, re.I)):
        return False
    published = datetime.fromtimestamp(item.published, HONG_KONG).date()
    try:
        edition = published.replace(month=month, day=day)
        date_text = launch_clause["date"]
        date_format = "%b %d %Y" if len(date_text.split()[0]) == 3 else "%B %d %Y"
        launch = datetime.strptime(f"{date_text} {published.year}", date_format).date()
        posted = datetime.strptime(lines[1][:10], "%d/%m/%Y").date()
    except ValueError:
        return False
    return (0 <= (edition - posted).days <= 14 and abs((published - edition).days) <= 7
            and edition < launch and 0 <= (launch - published).days <= 14)


def comparable_editions(left, right):
    def families(keys):
        return {k.rsplit(":", 1)[0] if ":" in k else "fc27" for k in keys
                if re.fullmatch(r"(?:[a-z0-9]+:)?(?:[0-9]+(?:\.[0-9]+)+|[0-9]{4}-[0-9]{2}-[0-9]{2})", k)}
    if any(k.startswith("hd2:platform:") for k in left) and any(k.startswith("hd2:platform:") for k in right):
        return True
    return bool(families(left) & families(right))


async def destination(channel, item, aliases, parent, since):
    """Read visible current history, including other writers' recaps, before choosing the send shape."""
    originals = {}
    references = set()
    related = set()
    uncertain = False
    uncertain_recap = False
    name = OFFICIAL_UPDATE_CHANNELS[item.channel]
    unidentified_hmt_release = (name == HMT and item.follow_kind == "english"
                                and hmt_release_candidate([item.title], item.body)
                                and not any(not k.startswith(("auto:", "follow:")) for k in aliases))
    item_articles = canonical_links(name, [item.url, *visible_links(item.body)])
    count = 0
    async for msg in channel.history(limit=1001, after=since):
        count += 1
        if count > 1000:
            raise ReviewError("Incomplete history")
        text, titles, keys, article = describe(msg, name)
        if msg.reference and msg.type == discord.MessageType.reply and re.search(r"[\u3400-\u9fff]", text):
            references.add(msg.reference.message_id)
        if native(msg):
            original = getattr(msg.reference, "message_id", None) or msg.id
            keys.add("follow:" + str(original))
        if msg.id != parent and not aliases.intersection(keys):
            # A shared canonical article with conflicting/multiple source evidence
            # is not proof of a distinct item, in either arrival order or game.
            if item_articles & canonical_links(name, message_links(msg)):
                raise ReviewError("shared article without a unique current source")
            # A relay may use a short link or a different title. Do not infer that an
            # unmatched nearby announcement lacking a comparable edition is a different release.
            # The reverse arrival order needs the same conservative guard: an
            # unidentifiable English fix cannot prove it differs from a recent
            # regional recap merely because it already has a native parent.
            if (unidentified_hmt_release and not native(msg) and "Con9sole 繁中整理" in text
                    and abs(msg.created_at.timestamp() - item.published) < 2 * 86400
                    and not distinct_hmt_notice(item, msg, article)):
                uncertain_recap = True
            relevant = (hmt_release_candidate(titles, text) if name == HMT else not unrelated_promotion(titles))
            separate_hmt_article = (name == HMT and article and article != item.url
                                    and current_article(name, item.title, item.url))
            if (native(msg) and relevant and not separate_hmt_article
                    and abs(msg.created_at.timestamp() - item.published) < 2 * 86400):
                if not any(not k.startswith(("auto:", "follow:")) for k in keys):
                    uncertain = True
                elif any(UPDATE.search(t) for t in titles[:2]) and not comparable_editions(aliases, keys):
                    uncertain = True
            continue
        if native(msg):
            if msg.flags.has_thread or (re.search(r"[\u3400-\u9fff]{5}", text) and not english_prose(source_text(msg))):
                raise ReviewError("existing local content")
            related.add(msg.id)
            # A source-only alias does not compete with the full English parent.
            # Still check its threads and Chinese replies before allowing a send.
            if parent and msg.id != parent and (item.follow_source == original or not source_text(msg)):
                continue
            if item.follow_kind == "english" and msg.id == parent:
                if source_text(msg) != item.body:
                    raise ReviewError("original changed after intake")
                # Older pending receipts may have only a Follow ID, with no URL alias.
                if name == HMT and archived_hmt_follow(msg):
                    raise ReviewError("archived WWM announcement")
            originals[msg.id] = msg
        elif re.search(r"[\u3400-\u9fff]", text):
            raise ReviewError("existing recap")
    if uncertain_recap or (uncertain and not originals) or len(originals) > 1 or related & references or (parent and parent not in originals):
        raise ReviewError("ambiguous or missing original")
    return next(iter(originals.values()), None)


async def deliver(cog, job):
    key, item, parent, aliases = job
    store = cog.automatic
    channel = cog.bot.get_channel(item.channel)
    if (not channel or channel.id != item.channel or channel.guild.id != config.GUILD_ID
            or cog.bot.user.id != BOT_ID or item.channel not in FOLLOW_CHANNELS):
        raise RuntimeError("Unverified update destination")
    perms = channel.permissions_for(channel.guild.me)
    if not (perms.view_channel and perms.read_message_history and perms.send_messages):
        raise RuntimeError("Update destination unavailable")
    # Include older origins and the whole delivery window, bounded independently of server lifetime.
    since = datetime.fromtimestamp(item.published - 7 * 86400, HONG_KONG)
    async def locate():
        if item.channel == DISCORD_INFO:
            return await discord_town_hall.original(channel, item, parent, since)
        return await destination(channel, item, aliases, parent, since)
    async def attach_original(found):
        if found is None or item.follow_source:
            return False
        follow = from_follow(found, time.time())
        if follow is None:
            raise ReviewError("unverified native origin")
        # History already established the article match; retain that evidence.
        follow = replace(follow, keys=tuple(sorted(set(follow.keys) | aliases)))
        await asyncio.to_thread(store.observe, follow, found.id, now=time.time())
        return True
    try:
        if await attach_original(await locate()):
            return
    except ReviewError:
        await asyncio.to_thread(store.finish, key, "held", from_stage="pending")
        return
    follow_job = None
    if (FOLLOW_CHANNELS[item.channel] == TFT and not riot_chinese(item)
            and any(alias.startswith("tft:") for alias in aliases)):
        # A Discord relay can arrive before the hourly website poll.
        for official in await fetch(cog.session, TFT, store):
            if aliases.intersection(official.keys) and official.published <= time.time():
                await asyncio.to_thread(store.observe, official, now=time.time())
                return
    if item.follow_kind == "english" and not riot_chinese(item):
        follow_job = await asyncio.to_thread(store.follow_job, key, item, parent, time.time())
        if follow_job is None:
            return
        queue = store.follow_queue
        if follow_job.stage == "translate":
            from core.gta_translation import TranslationLimit
            try:
                translated = await cog.translate_reviewed(follow_job.text, channel_id=item.channel)
            except TranslationLimit as exc:
                await asyncio.to_thread(queue.defer_quota, follow_job, str(exc), time.time())
                return
            if not re.search(r"[\u3400-\u9fff]", translated):
                raise ValueError("Translation has no Chinese text")
            if not await asyncio.to_thread(queue.advance, follow_job, "deliver", translated):
                return
            follow_job = await asyncio.to_thread(queue.claim, time.time(), message_id=parent)
            if follow_job is None:
                return
        content = follow_job.text
        if item.url not in content:
            content += f"\n\n官方來源：<{item.url}>"
    else:
        text = re.sub(r"@\S+|https?://\S+", "", item.title + "\n" + item.excerpt).strip()
        # English Follow bodies use the translation queue above.
        official_chinese = (OFFICIAL_UPDATE_CHANNELS[item.channel] == HMT or
                            riot_chinese(item))
        if not official_chinese:
            translated, ticket = await asyncio.to_thread(store.translation, item.url, text, time.time(),
                                                         provider_available=True, channel_id=item.channel)
            if ticket:
                translated = await cog.translate_reviewed(text, channel_id=item.channel)
                if not re.search(r"[\u3400-\u9fff]", translated):
                    raise ValueError("Translation has no Chinese text")
                await asyncio.to_thread(store.cache_result, ticket, translated)
            text = translated
        day = datetime.fromtimestamp(item.published, HONG_KONG).strftime("%d/%m/%Y")
        content = f"**{OFFICIAL_UPDATE_CHANNELS[item.channel]}｜Con9sole 繁中整理**\n{day} · 來源發布日期\n{text}\n\n官方來源：<{item.url}>"
        if riot_chinese(item):
            english = cog.tft_english_links.get(identities(TFT, item.title, item.url))
            if english:
                linked = f"{content}\n英文原文：<{english}>"
                if len(linked.encode("utf-16-le")) <= 4000:
                    content = linked
        if len(content.encode("utf-16-le")) > 4000:
            raise ValueError("Recap exceeds Discord limit")
    # Packet and parent are checked atomically with both queue send claims.
    try:
        found = await locate()
        if await attach_original(found):
            return
    except ReviewError:
        await asyncio.to_thread(store.finish, key, "held", from_stage="pending")
        return
    if not await asyncio.to_thread(store.claim_send, key, parent, item=item, follow_job=follow_job):
        return
    if follow_job:
        from cogs.gta_translation import reply_with_translation
        try:
            sent = await reply_with_translation(channel, replace(follow_job, text=content))
        except discord.HTTPException as exc:
            # 429 is a definitive rejection. Network failures and server errors
            # may have accepted the send and must retain both posting claims.
            if exc.status == 429:
                await asyncio.to_thread(store.rejected_follow, key, follow_job, time.time())
            raise
    else:
        reference = discord.MessageReference(message_id=found.id, guild_id=channel.guild.id,
                                             channel_id=channel.id, fail_if_not_exists=True) if found else None
        sent = await channel.send(content, reference=reference, mention_author=False, silent=True,
                                  allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
    await asyncio.to_thread(store.finish, key, "sent", from_stage="posting", message=sent.id)
