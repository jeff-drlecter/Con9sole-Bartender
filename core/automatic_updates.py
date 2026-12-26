"""Discover release notices from the games' publisher feeds and identify their Discord mirrors."""
from dataclasses import dataclass
from calendar import month_name
from datetime import datetime
from html import unescape
from html.parser import HTMLParser
import json
import logging
import re
from urllib.parse import urlsplit

from core import apex_updates, reviewed_games, fc_news
from core.fc27_publication import VERSION, mentioned_versions, normalized, source_version
from core.gta_translation import HONG_KONG, OFFICIAL_UPDATE_CHANNELS

# GetNewsForApp can also include journalism. Only accept the app's own announcements.
APPS = {"EA SPORTS FC": 4080220, "Apex Legends": 1172470, "NBA 2K": 4356430,
        "Battlefield 6": 2807960, "Helldivers 2": 553850, "Monster Hunter": 2246340,
        "Delta Force": 2507950, "GTA": 3240220}
HMT = "Where Winds Meet"
HMT_URL = "https://www.wherewindsmeetgame.com/hmt/news/"
# Non-numeric slugs do not identify releases by themselves. Only accept
# reviewed index rows (exact URL, HK publication date and headline).
HMT_ARTICLES = {
    HMT_URL + "official/BlossomsinBloomPatchNotes.html": ("2026-12-25", "12月25日2.5版本調整與修復公告"),
    HMT_URL + "official/Jiangnan1225.html": ("2026-12-25", "「陌上花正好」12月25日2.5.2版本內容一覽"),
}
TFT = "聯盟戰棋 TFT"
RIOT = "https://teamfighttactics.leagueoflegends.com"
TFT_INDEX = RIOT + "/zh-tw/news/tags/patch-notes/"
TFT_EN_INDEX = RIOT + "/en-us/news/tags/patch-notes/"
TFT_PATCH = re.compile(r"/(?:zh-tw|en-us)/news/game-updates/teamfight-tactics-patch-(\d{1,3})-(\d{1,2})(?:-notes)?/?")
DESTINATIONS = {name: cid for cid, name in OFFICIAL_UPDATE_CHANNELS.items()}
UPDATE = re.compile(r"patch notes?|hotfix|title update|latest update|game update|update summary|"
                    r"balance adjustments|bug fixes|maintenance update|版本更新|更新公告|版本内[容]|版本內容", re.I)
NUMBER = r"\d{1,3}(?:\.\d{1,3}){1,3}"
URL = re.compile(r"https://[^\s<>\[\]()]+")
STEAM_NEWS = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"


@dataclass(frozen=True)
class Notice:
    channel: int
    keys: tuple[str, ...]
    title: str
    excerpt: str
    url: str
    published: float
    body: str = ""  # Complete visible Follow text, never a website scrape.
    follow_source: int = 0
    follow_kind: str = ""  # english, source_only, or chinese; websites leave this empty.


def riot_chinese(item):
    return (item.channel == DESTINATIONS[TFT] and bool(item.excerpt)
            and item.url.startswith(RIOT + "/zh-tw/") and bool(current_article(TFT, item.title, item.url)))


def archived_hmt(item):
    # Existing databases can predate the newly recognised releases. Use their
    # reviewed publication day, even when Follow relays the link much later.
    return item.channel == DESTINATIONS[HMT] and any(
        key in HMT_ARTICLES and HMT_ARTICLES[key][0] <= "2026-12-25" for key in item.keys
    )


def fc_editions(title):
    versions = mentioned_versions(title)
    for value in re.findall(r"\bFC[™®]?\s*27\s+(?:\|\s*)?(?:Title Update\s+)?v(?:ersion\s+|\.\s*)?(" + VERSION + r")(?![\d.])", title, re.I):
        versions.add(normalized(value))
    return versions


def current_article(name, title, url):
    if not URL.fullmatch(url):
        return ""
    app = APPS.get(name)
    parsed = urlsplit(url)
    if name == HMT:
        canonical = url.split("#", 1)[0].split("?", 1)[0]
        if canonical in HMT_ARTICLES:
            return canonical
    if name == TFT:
        patch = TFT_PATCH.fullmatch(parsed.path)
        if parsed.scheme != "https" or parsed.netloc != urlsplit(RIOT).netloc or not patch:
            return ""
        versions = set(re.findall(r"(?<![\d.])" + NUMBER + r"(?![\d.])", title))
        return RIOT + parsed.path if not versions or versions == {".".join(patch.groups())} else ""
    steam = re.fullmatch(rf"/(?:news/app/{app}/view|(?:app|games|ogg)/{app}/announcements/detail)/(\d+)/?", parsed.path)
    if (app and parsed.netloc in {"store.steampowered.com", "steamcommunity.com"} and steam
            and ((parsed.netloc == "store.steampowered.com") == parsed.path.startswith("/news/app/"))):
        return f"https://store.steampowered.com/news/app/{app}/view/{steam[1]}"
    if name == "EA SPORTS FC":
        edition = source_version(url)
        versions = fc_editions(title)
        if edition:
            return url if not versions or versions == {edition} else ""
        if fc_news.article(url):
            declared = fc_news.topic(title)
            linked = {k for k in fc_news.aliases("", url) if k.startswith(("fc27:season:", "fc27:notes:"))}
            if (declared and linked and declared not in linked) or fc_editions(title):
                return ""
            return url
        return ""
    if name == "Apex Legends" and apex_updates.article_key(url):
        day = apex_updates.dated_hotfix(url)
        editions = apex_updates.relay_keys(title, VERSION)
        return url if not day or not editions or "apex:" + day in editions else ""
    for game, route in reviewed_games.ROUTES.items():
        item = reviewed_games.source(game, url) if route.channel == name else None
        if item:
            editions = set(re.findall(r"(?<![\d.])" + NUMBER + r"(?![\d.])", title))
            if item.edition and not re.fullmatch(reviewed_games.DAY, item.edition) and editions and item.edition not in editions:
                return ""
            return url
    return ""


def identities(name, title, article="", *, steam=False):
    game = next((g for g, r in reviewed_games.ROUTES.items() if r.channel == name), None)
    # The body may mention releases superseded by this one. Only the headline and
    # its linked publisher article identify the release being announced.
    article = current_article(name, title, article)
    if name == HMT and article in HMT_ARTICLES:
        return (article,)  # Same-day releases can share a headline or maintenance date.
    combined = title + "\n" + article
    if name == TFT:
        patch = TFT_PATCH.fullmatch(urlsplit(article).path)
        if patch:
            return ("tft:" + ".".join(patch.groups()),)
        versions = re.findall(r"(?:teamfight tactics|tft)\s+patch\s+(\d+\.\d+)(?![.\w])", title, re.I)
        return ("tft:" + versions[0],) if len(versions) == 1 else ()
    if name == "Apex Legends":
        keys = apex_updates.relay_keys(combined, VERSION)
    elif name == "EA SPORTS FC":
        keys = fc_editions(title) | mentioned_versions(article) | fc_news.aliases(title, article)
    else:
        keys = reviewed_games.relay_keys(game, combined, combined.splitlines())
        if name == "GTA":
            keys |= reviewed_games.relay_keys("gtaweek", combined, combined.splitlines())
    # URLs and exact edition identities survive translations and Discord title changes.
    app = APPS.get(name)
    for url in URL.findall(combined):
        match = re.fullmatch(rf"https://(?:store\.steampowered\.com/news/app/{app}/view/|steamcommunity\.com/(?:app|games|ogg)/{app}/announcements/detail/)(\d+)/?(?:\?[^ ]*)?", url.rstrip(".,"))
        if app and match:
            keys.add(f"steam:{app}:{match[1]}")
    patterns = {"nba27": r"(?:patch notes|NBA\s*2K27)\s*v", "hd2": r"(?:patch|hotfix|liberty:)\s*v?",
                "wilds": r"\bver\.\s*"}
    if game in patterns:
        versions = re.findall(patterns[game] + "(" + NUMBER + r")(?!\w|\.\d)", title, re.I)
        if len(set(versions)) == 1:
            version = versions[0]
            if game == "nba27":
                keys.add(f"nba27:{version}")
            else:
                platforms = {platform for platform, regex in (
                    ("PC", r"\b(?:PC|Steam)\b"), ("PS5", r"\b(?:PS5|PlayStation 5)\b"),
                    ("Xbox", r"\bXbox\b")) if re.search(regex, title, re.I)}
                if steam and not platforms:
                    platforms.add("PC")
                if game == "hd2":
                    keys.update(f"hd2:platform:{version}:{p}" for p in platforms)
                elif platforms == {"PC"}:
                    keys.add(f"wilds:{version} / Steam")
    # Connect cross-platform operator receipts to numbered or dated feed headings.
    if game == "delta":
        date_match = re.search(r"\b(" + "|".join(month_name[1:]) + r") (\d{1,2}) Update\b", title, re.I)
        if date_match:
            # Bind the year below when the source publication date is known.
            keys.add("month-day:delta:" + date_match[1].lower() + "-" + date_match[2])
    for url in URL.findall(combined):
        for g, route in reviewed_games.ROUTES.items():
            if route.channel != name:
                continue
            item = reviewed_games.source(g, url.rstrip(".,"))
            if item and item.edition and g in {"bf6", "gtao", "nba27"}:
                keys.add(f"{g}:{item.edition}")
            if g == "delta" and item and item.edition:
                keys.add("delta:day:" + item.edition)
            if g == "gtaweek" and item:
                keys.add(item.key)
    title_alias = reviewed_games.title_key("auto:" + name, title)
    if title_alias and (re.search(r"\d", title) or len(title.split()) >= 5):
        keys.add(title_alias)
    return tuple(sorted(keys))


def tft_notices(body, locale="zh-tw"):
    data = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', body.decode(), re.S)
    if not data:
        raise ValueError("Riot patch index missing")
    try:
        return _riot_articles(json.loads(data[1]), locale)
    except (AttributeError, TypeError, KeyError) as exc:
        raise ValueError("Malformed Riot patch index") from exc


def _riot_articles(payload, locale):
    blades = payload["props"]["pageProps"]["page"]["blades"]
    notices = []
    for blade in blades:
        for item in blade.get("items", []):
            if not any(tag.get("machineName") == "patch_notes" for tag in item.get("tags", [])):
                continue
            path = item["action"]["payload"]["url"]
            title = item["title"]
            url = current_article(TFT, title, RIOT + path)
            if not url or not path.startswith(f"/{locale}/"):
                continue
            stamp = datetime.fromisoformat(item["publishedAt"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("Missing Riot publication timezone")
            summary = excerpt(item["description"]["body"], ea_patch=True)
            if not summary:
                raise ValueError("Missing Riot patch description")
            notices.append(Notice(DESTINATIONS[TFT], identities(TFT, title, url), title,
                                  summary, url, stamp.timestamp()))
    if not notices:
        raise ValueError("No verified TFT patch articles")
    return notices


def dated_keys(keys, stamp):
    dated = datetime.fromtimestamp(stamp, HONG_KONG)
    year = dated.year
    result = set()
    for key in keys:
        if key.startswith("auto:"):
            result.add(key + ":" + dated.strftime("%Y-%m-%d"))
        elif key.startswith("month-day:delta:"):
            month, day = key.rsplit(":", 1)[1].split("-")
            try:
                date = datetime.strptime(f"{year} {month} {day}", "%Y %B %d").date()
            except ValueError:
                continue
            result.update({"delta:day:" + date.isoformat(), "delta:platform:" + date.isoformat() + ":PC"})
        else:
            result.add(key)
    return tuple(sorted(result))


def excerpt(text, *, ea_patch=False):
    # Preserve the contiguous opening, including platform/condition headings.
    # Never skip an overlong clause to extract an apparently unconditional change below it.
    text = re.sub(r"\[(?:img|previewyoutube|previewogg)\b[^\]]*\].*?\[/(?:img|previewyoutube|previewogg)\]", "", text, flags=re.I | re.S)
    text = re.sub(r"\[/(?:p|h[1-6]|list)\]|\[\*\]|</(?:p|h[1-6]|li)>|<br\s*/?>", "\n", text, flags=re.I)
    # EA RSS is HTML. Square brackets such as [Switch 2] qualify the fix.
    markup = r"<[^>]{1,250}>" if ea_patch else r"<[^>]{1,250}>|\[(?:/?[a-z*][^\]]{0,220})\]"
    text = unescape(re.sub(markup, "", text, flags=re.I))
    text = re.sub(r"https?://\S+|<[@#][!&]?\d+>|@\w+", "", text)
    pieces = re.split(r"(?<=[.!?。！？])(?:\s+|(?=[A-Z\u3400-\u9fff]))|\n+", text)
    picked = []
    statements = 0
    for part in pieces:
        part = " ".join(part.split()).strip()
        if not part:
            continue
        if ea_patch:
            # EA may update the web article's rollout status before its RSS copy.
            if not picked and re.fullmatch(r"EA SPORTS FC 27 version [0-9.]+ (?:will be live soon|is now live)"
                                           r" and includes the updates below\.", part, re.I):
                continue
            if part.startswith(("Want to provide us direct feedback", "Thanks to those who")):
                break
        if sum(map(len, picked)) + len(part) > 450 or part.endswith(("...", "…")):
            break
        if re.search(r"join.{0,12}discord|click here|subscribe", part, re.I):
            break
        picked.append(part)
        if part.endswith((".", "!", "?", "。", "！", "？")):
            statements += 1
        if statements == (4 if ea_patch else 2) or len(picked) >= (10 if ea_patch else 5):
            break
    return "\n".join(picked) if statements or len(picked) > 1 else ""


def ea_notices(raw):
    for title, url, stamp, body in fc_news.entries(raw):
        keys = dated_keys(identities(fc_news.GAME, title, url), stamp)
        yield Notice(DESTINATIONS[fc_news.GAME], keys, title, excerpt(body, ea_patch=bool(fc_news.patch_edition(title))), url, stamp)


def steam_notices(name, raw):
    app = APPS[name]
    feed = json.loads(raw)["appnews"]
    if feed["appid"] != app or not isinstance(feed["newsitems"], list):
        raise ValueError("Wrong Steam publisher feed")
    result = []
    invalid = 0
    for row in feed["newsitems"]:
        try:
            item = _steam_notice(name, app, row)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            invalid += 1
            continue
        if item is not None:
            result.append(item)
    if invalid:
        logging.getLogger(__name__).warning("Skipped malformed Steam records game=%s count=%d", name, invalid)
        if invalid == len(feed["newsitems"]):
            raise ValueError("No readable Steam records")
    return result


def _steam_notice(name, app, row):
    if (row["appid"] != app or row["feedname"] != "steam_community_announcements"
            or row["feed_type"] != 1):
        return None
    stamp = row["date"]
    if (type(row["feed_type"]) is not int or not isinstance(row["title"], str) or not isinstance(row["contents"], str)
            or not isinstance(row.get("tags", []), list) or type(stamp) is not int or stamp <= 0):
        raise ValueError("Invalid Steam record fields")
    title, body, gid = row["title"].strip(), row["contents"], str(row["gid"])
    if not re.fullmatch(r"[1-9]\d{5,20}", gid) or not 1 <= len(title) <= 200:
        return None
    eligible = UPDATE.search(title) or "patchnotes" in row.get("tags", [])
    if name == fc_news.GAME and fc_news.eligible(title):
        eligible = True
    if name == "GTA":
        eligible = eligible or ("GTA Online" in body and re.search(r"this week|weekly|heist event", body, re.I))
    if not eligible:
        return None
    url = f"https://steamstore-a.akamaihd.net/news/externalpost/steam_community_announcements/{gid}"
    if row.get("url") != url:
        return None
    keys = set(dated_keys(identities(name, title, steam=True), stamp))
    keys.add(f"steam:feed:{app}:{gid}")
    return Notice(DESTINATIONS[name], tuple(sorted(keys)), title, excerpt(body), url, stamp)


class HmtIndex(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows = []
        self.item = None
        self.field = None
        self.seen = False
        self.list_depth = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "ul" and (self.list_depth or "news_list" in (attrs.get("class") or "").split()):
            self.seen = True
            self.list_depth += 1
        if tag == "a" and self.list_depth:
            self.item = self.field = None
            url = attrs.get("href") or ""
            if url in HMT_ARTICLES or reviewed_games.source("wwmhmt", url):
                self.item = {"url": url, "title": attrs.get("title", "")}
        if tag == "p" and self.item is not None:
            field = attrs.get("class")
            self.field = field if field in ("date_year", "date_day", "news_text") else None

    def handle_data(self, data):
        if self.item is not None and self.field:
            self.item[self.field] = self.item.get(self.field, "") + data

    def handle_endtag(self, tag):
        if tag == "ul" and self.list_depth:
            self.list_depth -= 1
            if not self.list_depth:
                self.item = self.field = None
        if tag == "p":
            self.field = None
        if tag == "a" and self.item is not None:
            self.rows.append(self.item)
            self.item = None
            self.field = None


def hmt_notices(raw):
    parser = HmtIndex()
    parser.feed(raw.decode("utf-8"))
    if not parser.seen or not parser.rows:
        raise ValueError("Unrecognised HMT news index")
    result = []
    for item in parser.rows:
        url, title = item["url"], item["title"]
        reviewed = HMT_ARTICLES.get(url)
        if reviewed:
            stamp = item.get("date_year", "") + "." + item.get("date_day", "")
            if (stamp != reviewed[0].replace("-", ".") or title != reviewed[1]
                    or not item.get("news_text", "").strip()):
                continue
        day = datetime.strptime(item["date_year"] + "." + item["date_day"], "%Y.%m.%d").replace(tzinfo=HONG_KONG)
        keys = set(identities(HMT, title, url))
        if not reviewed:
            effective = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", item["news_text"])
            if effective:
                keys.add("wwmhmt:" + "-".join(x.zfill(2) for x in effective.groups()))
        result.append(Notice(DESTINATIONS[HMT], tuple(sorted(keys)), title, excerpt(item["news_text"]), url, day.timestamp()))
    return result
