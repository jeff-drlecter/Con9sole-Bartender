"""FC27 publisher syndication only. No HTML crawling or user forum topics."""
from calendar import month_name
from email.utils import parsedate_to_datetime
import re
from xml.etree import ElementTree

from core.fc27_publication import BOARD, NEWS, HUB, VERSION, normalized, source_version

GAME = "EA SPORTS FC"
RSS = "https://forums.ea.com/t5/s/tghpe58374/rss/board?board.id=ea-sports-fc-game-info-hub-en"
MONTHS = "|".join(month_name[1:])


def promotion(text):
    return bool(re.search(r"\b(?:store|offers?|sale|discount|giveaway|rewards?|trailer|preview|teaser|reminder|ends?|recap|Q&A)\b", text, re.I))


def topic(title):
    """Only launch announcements, not e.g. a mid-season store offer or Q&A."""
    text = re.sub(r"^(?:ea sports )?fc[™®]?\s*27\s*[|:–—-]?\s*", "", title.strip(), flags=re.I)
    if promotion(text):
        return ""
    if match := re.match(r"Season\s+(\d{1,2})\s*(?::|[–—-]|Update\b|$)", text, re.I):
        return "fc27:season:" + str(int(match[1]))
    if re.search(r"\bdeveloper notes\b", text, re.I):
        scope = re.search(r"\b(The Grounds|Gameplay|FUT|Clubs|Career Mode|Ultimate Team)\b", text, re.I)
        month = re.search(rf"\b({MONTHS})\b", text, re.I)
        if scope and month:
            mode = scope[1].lower().replace("ultimate team", "fut").replace(" ", "-")
            return f"fc27:notes:{mode}:{month[1].lower()}"
    return ""


def patch_edition(title):
    match = re.fullmatch(rf"(?:EA SPORTS )?FC[™®]?\s*27\s*\|\s*Title Update(?: notes)?\s+v({VERSION})", title, re.I)
    return normalized(match[1]) if match else None


def eligible(title):
    return bool(re.match(r"^(?:EA SPORTS )?FC[™®]?\s*27\b", title, re.I)
                and (topic(title) or re.search(r"\bDeveloper Notes\b", title, re.I)))


def article(url):
    if promotion(url.rsplit("/", 2)[-2] if url.startswith(HUB) else url.split("/ba-p/")[0].rsplit("/", 1)[-1]):
        return ""
    if url.startswith(NEWS) and re.fullmatch(
            r"fc-?27-(?:season-\d{1,2}(?:-[a-z0-9-]+)?|[a-z0-9-]+-developer-notes)", url[len(NEWS):]):
        return url
    if url.startswith(BOARD) and re.fullmatch(r"[\w%-]+/ba-p/[1-9]\d+", url[len(BOARD):]):
        return url
    if (url.startswith(HUB) and re.fullmatch(r"[\w%™-]+/[1-9]\d+", url[len(HUB):])
            and re.search(r"-(?:season-\d+|developer-notes)-", url[len(HUB):])):
        return url
    return ""


def aliases(title, url):
    keys = set()
    if key := topic(title):
        keys.add(key)
    if article(url) and not promotion(title):
        if url.startswith(NEWS):
            keys.add(url)
            if key := topic(url[len(NEWS):].replace("-", " ")):
                keys.add(key)
            if match := re.match(r"fc-?27-season-(\d+)(?:-|$)", url[len(NEWS):]):
                keys.add("fc27:season:" + match[1])
        else:
            keys.add("fc27:hub:" + url.rsplit("/", 1)[1])
            if match := re.search(r"-season-(\d{1,2})(?:-|/)", url, re.I):
                keys.add("fc27:season:" + match[1])
    return keys


def entries(raw):
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper() or b"\x00" in raw:
        raise ValueError("Unexpected EA RSS declarations")
    try:
        channel = ElementTree.fromstring(raw).find("channel")
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid EA RSS") from exc
    if (channel is None or channel.findtext("link") != BOARD + "bg-p/ea-sports-fc-game-info-hub-en"
            or not channel.findall("item")):
        raise ValueError("Unexpected EA board")
    for row in channel.findall("item"):
        title = row.findtext("title", "").strip()
        url = row.findtext("link", "")
        author = row.findtext("{http://purl.org/dc/elements/1.1/}creator", "")
        if not author.startswith("EA_"):
            continue
        if not (url.startswith(BOARD) and article(url) and 0 < len(title) <= 200):
            continue
        edition = source_version(url)
        if edition or patch_edition(title):
            if not edition or patch_edition(title) != edition:
                continue
        elif not eligible(title):
            continue
        try:
            date = parsedate_to_datetime(row.findtext("pubDate", ""))
            stamp = date.timestamp()
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError("Invalid EA RSS publication date") from exc
        if not date.tzinfo:
            raise ValueError("Missing EA timezone")
        yield title, url, stamp, row.findtext("description", "")
