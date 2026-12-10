"""Private local search over active member-facing menu paths. No action is run by a search."""
import unicodedata

import discord

from core.card_navigation import MainMenuButton
from core.ui import SafeModal
from data.menu_registry import QUICK_MENU_ITEMS, SECTION_MENU_ITEMS
from features.language_preferences import language, localize_menu, menu_text

# Only labels/aliases affect matching. Never use admin, retired or member-specific data.
ALIASES = {
    "squad_plans": ("今晚有空", "新手友善", "再約隊友", "找隊友", "搵機友", "開局", "約一局", "預約", "lfg"),
    "tempvc": ("語音房", "開咪", "voice"),
    "guild_cards": ("公會卡", "球會", "guild"),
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


def find_paths(text, code):
    query = _key(text[:80])
    if not query:
        return []
    matches = []

    def visit(items, parent=(), sections=()):
        for item in items:
            if item.admin_only or item.id in ("quick_bar", "home_menu", "menu_search"):
                continue
            path = (*parent, menu_text(item.label, code))
            score = _strength(query, (item.label, path[-1], menu_text(item.label, "tw"),
                                      *ALIASES.get(item.id, ())))
            if score:
                matches.append((score, " → ".join(path)))
            if item.id in SECTION_MENU_ITEMS and item.id not in sections:
                visit(SECTION_MENU_ITEMS[item.id], path, (*sections, item.id))

    visit(QUICK_MENU_ITEMS)
    # Sign-in deliberately stays a channel-bound command and has no menu action.
    score = _strength(query, ("每日簽到", "簽到", "check in", "領幣"))
    if score:
        matches.append((score, "每日簽到頻道 → `/簽到`"))
    return [path for _, path in sorted(matches, key=lambda item: -item[0])[:4]]


class MenuSearchModal(SafeModal, title="搜尋功能"):
    query = discord.ui.TextInput(label="想找哪個功能？", placeholder="例如：21 點、今晚有空、簽到", max_length=80)

    def __init__(self, cog):
        super().__init__()
        self.cog = cog

    async def on_submit(self, interaction):
        code = language(interaction.user)
        paths = find_paths(self.query.value, code)
        if paths:
            heading = "喺主選單可以咁搵：" if code == "hk" else "你可以在這些位置找到功能："
            message = heading + "\n" + "\n".join(f"• {path}" for path in paths)
        elif code == "hk":
            message = "未搵到對應功能。試下「21 點」、「約局」或「簽到」。"
        else:
            message = "找不到對應功能。試試「21 點」、「約局」或「簽到」。"
        # Offer the matching private section, never execute a matched action.
        from features.menu_views import QuickBarView
        view = QuickBarView(self.cog)
        for button in list(view.children):
            label = menu_text(button.item.label, code)
            show_section = (button.item.id in SECTION_MENU_ITEMS and
                            any(path == label or path.startswith(label + " → ") for path in paths))
            if not show_section and button.item.id != "menu_search":
                view.remove_item(button)
        view.add_item(MainMenuButton(row=4))
        _, view = localize_menu(interaction.user, view=view)
        await interaction.response.send_message(message, ephemeral=True, view=view,
                                                allowed_mentions=discord.AllowedMentions.none())
