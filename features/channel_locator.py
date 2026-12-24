"""Explicit game queries only. No channel enumeration, HTTP or result cache."""
import unicodedata

import discord

import config
from core import gta_translation as updates
from core.channel_names import SQUAD_CHAT_LABELS, squad_chat_label
from features.squad_game_chat import GATHER_ROUTES, pinned_chat


_GAMES = {
    "fc": ("FC27", "EA FC 27", "EA SPORTS FC 27"),
    "tft": ("TFT", "聯盟戰棋", "Teamfight Tactics", "聯盟戰棋 TFT"),
    "gta": ("GTA VI", "GTA 6", "Grand Theft Auto VI", "Grand Theft Auto 6", "俠盜獵車手6"),
}
_USES = {
    "chat": ("吹水", "聊天", "組隊", *SQUAD_CHAT_LABELS),
    "news": ("官方更新", "更新"),
    "guide": ("攻略", "攻略庫", "攻略情報庫"),
}
_NEWS = {"fc": updates.FC_CHANNEL_ID, "tft": updates.TFT_CHANNEL_ID}
# The forum inventory includes older editions, so pin the edition as well as the ID.
_GUIDES = {
    "fc": (1550132905802469387, "fc27"),
    "tft": (1580883424162480278, "tft"),
    "gta": (1520417922873561169, "gta-vi"),
}


def _key(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _intent(text):
    query = _key(text)
    hits = set()
    for game, aliases in _GAMES.items():
        for alias in aliases:
            key = _key(alias)
            if query == key:
                hits.add((game, None))
            for use, words in _USES.items():
                if any(query in (key + word, word + key) for word in words):
                    hits.add((game, use))
    return hits.pop() if len(hits) == 1 else None


def _routes(game):
    guide, edition = _GUIDES.get(game, (None, ""))
    forum = (guide, f"{edition}-攻略情報庫🗂️")
    # GTA Online routes are not verified destinations for GTA VI.
    if game == "gta":
        return {"guide": forum}
    if game == "fc":
        chat = config.FC_WELCOME_PILOT_CHANNEL_ID
    else:
        ids = [cid for cid, (_, slug, _) in GATHER_ROUTES.items() if slug == game]
        chat = ids[0] if len(ids) == 1 else None
    news = _NEWS.get(game)
    return {
        "chat": (chat, game),
        "news": (news, f"官方更新-{game}📢"),
        "guide": forum,
    }


def _visible_label(guild, members, cid, expected, use, code):
    if use == "news" and cid not in updates.OFFICIAL_UPDATE_CHANNELS:
        return ""
    if use == "guide" and cid not in config.GAME_GUIDE_FORUM_IDS:
        return ""
    channel = guild.get_channel(cid)
    if use == "guide":
        if not isinstance(channel, discord.ForumChannel) or channel.type != discord.ChannelType.forum:
            return ""
    elif not isinstance(channel, discord.TextChannel) or channel.type not in (
        discord.ChannelType.text, discord.ChannelType.news
    ):
        return ""
    if channel.guild is not guild or channel.id != cid:
        return ""
    if use == "chat":
        if not pinned_chat(channel, expected):
            return ""
        # Retain localized short labels for the two historic names. A rename
        # changes the visible caption only, never the ID or the search aliases.
        label = squad_chat_label(channel.name, expected)
        if label:
            label = label if code == "hk" else "聊天組隊"
        else:
            # Do not embed link syntax, mentions or control characters in a link caption.
            name = channel.name
            if not name.isprintable() or any(ch in name for ch in "[]<>@:/"):
                label = "聊天組隊"
            else:
                label = discord.utils.escape_markdown(name, ignore_links=False)
    else:
        if channel.name != expected:
            return ""
        label = "官方更新" if use == "news" else "攻略情報庫"
    return label if all(channel.permissions_for(m).view_channel is True for m in members) else ""


def channel_links(interaction, text, code):
    intent = _intent(text)
    if not intent:
        return ""
    game, target = intent
    try:
        guild, user = interaction.guild, interaction.user
        if (not guild or guild.unavailable is not False
                or guild.id != config.GUILD_ID or interaction.guild_id != guild.id):
            return ""
        # The submit payload and member cache can disagree during a role change.
        current = guild.get_member(user.id)
        members = (user,) if current is user else (user, current)
        if not all(isinstance(m, discord.Member) and m.guild is guild
                   and m.id == user.id and m.bot is False for m in members):
            return ""
        # Member.roles silently omits roles missing from the local guild cache.
        if not guild.default_role or any(guild.get_role(r) is None for m in members for r in m._roles):
            return ""
        routes = {slug: _routes(slug) for slug in _GAMES}
        ids = [cid for group in routes.values() for cid, _ in group.values()]
        links = []
        for use, (cid, expected) in routes[game].items():
            if target and use != target:
                continue
            if type(cid) is not int or cid <= 0 or ids.count(cid) != 1:
                continue
            label = _visible_label(guild, members, cid, expected, use, code)
            if label:
                links.append(f"[{label}](<https://discord.com/channels/{guild.id}/{cid}>)")
        return f"**{_GAMES[game][0]}**　" + " · ".join(links) if links else ""
    except (AttributeError, LookupError, TypeError, ValueError, RuntimeError, discord.DiscordException):
        # Indeterminate access must look identical to a query with no result.
        return ""
