"""Private local search over active member-facing menu paths. No action is run by a search."""
import logging
import re
import unicodedata
from typing import NamedTuple

import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeModal
from data.menu_registry import MenuItem, QUICK_MENU_ITEMS, SECTION_MENU_ITEMS
from features.channel_locator import channel_links
from features.language_preferences import language, localize_menu, menu_text

# Only labels/aliases affect matching. Never use admin, retired or member-specific data.
ALIASES = {
    "intro": ("認識助手", "新手教學", "使用指南"),
    "tonight": ("今晚有咩玩", "今晚有什麼玩", "新手友善"),
    "squad_plans": ("再約隊友", "搵隊友", "找隊友", "搵機友", "開局", "約一局", "預約", "lfg"),
    "tempvc": ("語音房", "開咪", "voice"),
    "guild_cards": ("公會卡", "球會", "guild"),
    "daily_bar": ("每日任務", "每日小任務", "daily_bar"),
    "bar_order": ("排單", "四杯", "解謎"),
    "blackjack": ("廿一點", "二十一點", "21點", "bj", "牌桌示範"),
    "club_games": ("骰寶", "買大小", "骰子"),
    "dice_duel": ("玩家對戰", "鬥骰", "比點數"),
    "community_rank": ("等級", "經驗值", "exp", "level",  "俱樂部幣餘額"),
    "card_style": ("會員卡風格", "分享用名片", "個人化會員卡"),
    "anniversary": ("周年", "週年", "入會紀念日"),
    "weekly_recap": ("本週回顧", "上週回顧", "上周回顧"),
    "language": ("廣東話", "粵語", "台灣", "臺灣", "香港", "繁中"),
    "squad_subscriptions": ("組隊提醒", "通知設定"),
    "invite": ("邀請連結", "邀請碼", "invite"),
    "support": ("求助", "幫手", "協助"),
}


def _key(text):
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).casefold() if ch.isalnum())


def _strength(query, labels):
    keys = tuple(filter(None, map(_key, labels)))
    if query in keys:
        return 3
    if any(query in label for label in keys):
        return 2
    return int(any(len(label) >= 2 and label in query for label in keys))


class SearchMatch(NamedTuple):
    score: int
    path: str
    button: MenuItem | None


def _matches(text, code, *, catalog=None):
    text = text[:80]
    query = _key(text)
    if not query and catalog is None:
        return []
    matches = []

    def visit(items, parent=(), sections=(), section_button=None):
        for item in items:
            if item.admin_only or item.id in ("quick_bar", "home_menu", "menu_search"):
                continue
            path = (*parent, menu_text(item.label, code))
            labels = (item.label, path[-1], menu_text(item.label, "tw"), *ALIASES.get(item.id, ()))
            score = _strength(query, labels) if query else 0
            # Preserve boundaries for IG inside longer queries: 搵IG and IG link, not Teamfight.
            if item.id == "instagram" and score == 1:
                normalized = unicodedata.normalize("NFKC", text).casefold()
                if not re.search(r"(?<![a-z0-9])ig(?![a-z0-9])", normalized):
                    score = 0
            # Only offer direct buttons that open a private page. Other matches
            # guide the player to their top-level section, as before.
            button = section_button
            if item.id in {"squad_plans", "tonight", "guild_cards", "daily_bar", "bar_order"}:
                button = item
            elif not parent and item.id in SECTION_MENU_ITEMS:
                button = item
            if catalog is not None:
                catalog.append((labels, item.id == "instagram", " → ".join(path), button))
            if score:
                matches.append(SearchMatch(score, " → ".join(path), button))
            if item.id in SECTION_MENU_ITEMS and item.id not in sections:
                visit(SECTION_MENU_ITEMS[item.id], path, (*sections, item.id), button)

    visit(QUICK_MENU_ITEMS)
    # Sign-in deliberately stays a channel-bound command and has no menu action.
    labels = ("每日簽到", "簽到", "check in", "領幣")
    if catalog is not None:
        catalog.append((labels, False, "每日簽到頻道 → `/簽到`", None))
    score = _strength(query, labels) if query else 0
    if score:
        matches.append(SearchMatch(score, "每日簽到頻道 → `/簽到`", None))
    return sorted(matches, key=lambda match: -match.score)[:4]


def find_paths(text, code):
    return [match.path for match in _matches(text, code)]


class MenuSearchModal(SafeModal, title="搜尋功能"):
    query = discord.ui.TextInput(label="搜尋功能或遊戲頻道 (Beta)", placeholder="例如 21 點、簽到、TFT 攻略", max_length=80)

    def __init__(self, cog, *, ranker=None):
        super().__init__()
        self.cog = cog
        self.ranker = ranker

    async def on_submit(self, interaction):
        code = language(interaction.user)
        # The optional worker has no interaction object or reply capability.
        matches = (_matches(self.query.value, code) if self.ranker is None
                   else await self.ranker.lookup(self.query.value, code))
        if matches:
            heading = "喺主選單可以咁搵：" if code == "hk" else "你可以在這些位置找到功能："
            message = heading + "\n" + "\n".join(f"• {match.path}" for match in matches)
        elif links := channel_links(interaction, self.query.value, code):
            message = links
        elif code == "hk":
            message = "未搵到對應功能。試下「21 點」、「約局」或「簽到」。"
        else:
            message = "找不到對應功能。試試「21 點」、「約局」或「簽到」。"
        # Reuse private navigation callbacks. Search itself must never start an action.
        from features.menu_views import QuickBarView, RegistryButton
        view = QuickBarView(self.cog)
        destinations = {match.button.id: match.button for match in matches if match.button}
        for button in list(view.children):
            if button.item.id != "menu_search" and button.item.id not in destinations:
                view.remove_item(button)
        for item in destinations.values():
            if item.layer != "quick":
                view.add_item(RegistryButton(item))
        view.add_item(MainMenuButton(row=4))
        _, view = localize_menu(interaction.user, view=view)
        try:
            await interaction.response.send_message(message, ephemeral=True, view=view,
                                                    allowed_mentions=discord.AllowedMentions.none())
        except Exception as error:
            if self.ranker is None:
                raise
            # A partial ACK can also fail inside SDK parsing after acceptance.
            # Do not enter SafeModal's error reply path or replay the interaction.
            logging.getLogger(__name__).warning("Search response unconfirmed (%s)", type(error).__name__)
