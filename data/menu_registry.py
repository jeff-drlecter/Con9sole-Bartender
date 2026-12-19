from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

ButtonStyleName = Literal["primary", "secondary", "success", "danger", "link"]
MenuLayer = Literal["quick", "home", "admin", "records", "rankings", "social", "info", "entertainment"]


@dataclass(frozen=True)
class MenuItem:
    id: str
    label: str
    emoji: str
    style: ButtonStyleName
    layer: MenuLayer
    row: int
    cog: str | None = None
    method: str = "menu_entry"
    admin_only: bool = False
    url: str | None = None
    description: str = ""


# Keep previous custom IDs routable for messages posted before Quick Bar v1.
LEGACY_QUICK_MENU_ITEMS: list[MenuItem] = [
    MenuItem(
        id="home_menu",
        label="Menu",
        emoji="⬅️",
        style="secondary",
        layer="quick",
        row=0,
        cog="Menu",
        method="open_home_menu_from_button",
        description="進入吧枱主頁",
    ),
    MenuItem(
        id="team",
        label="組隊",
        emoji="👥",
        style="primary",
        layer="quick",
        row=0,
        cog="Teams",
        method="menu_entry",
        description="召集隊友",
    ),
    MenuItem(
        id="tempvc",
        label="小隊 call",
        emoji="🎧",
        style="primary",
        layer="quick",
        row=1,
        cog="TempVC",
        method="menu_entry",
        description="建立臨時語音房",
    ),
    MenuItem(
        id="tempvc_control",
        label="控制",
        emoji="🎛️",
        style="primary",
        layer="quick",
        row=1,
        cog="TempVC",
        method="open_control_panel_from_menu",
        description="管理目前身處的小隊 call",
    ),
    MenuItem(
        id="cheers",
        label="",
        emoji="🎉",
        style="success",
        layer="quick",
        row=2,
        cog="Cheers",
        method="menu_entry",
        description="打氣時間",
    ),
    MenuItem(
        id="cheers_target",
        label="",
        emoji="🙌",
        style="primary",
        layer="quick",
        row=2,
        cog="Cheers",
        method="cheer_for_member_entry",
        description="幫人打氣",
    ),
    MenuItem(
        id="drink",
        label="",
        emoji="🍹",
        style="success",
        layer="quick",
        row=2,
        cog="Drink",
        method="menu_entry",
        description="調酒",
    ),
    MenuItem(
        id="drink_gift",
        label="",
        emoji="🥂",
        style="primary",
        layer="quick",
        row=2,
        cog="Drink",
        method="gift_drink_entry",
        description="賜酒",
    ),
]


LEGACY_HOME_MENU_ITEMS: list[MenuItem] = [
    MenuItem(
        id="team",
        label="組隊",
        emoji="👥",
        style="primary",
        layer="home",
        row=0,
        cog="Teams",
        method="menu_entry",
        description="召集隊友",
    ),
    MenuItem(
        id="tempvc",
        label="小隊 call",
        emoji="🎧",
        style="primary",
        layer="home",
        row=0,
        cog="TempVC",
        method="menu_entry",
        description="建立臨時語音房",
    ),
    MenuItem(
        id="tempvc_control",
        label="小隊 call 控制",
        emoji="🎛️",
        style="primary",
        layer="home",
        row=0,
        cog="TempVC",
        method="open_control_panel_from_menu",
        description="管理目前身處的小隊 call",
    ),
    MenuItem(
        id="cheers",
        label="打氣",
        emoji="🎉",
        style="success",
        layer="home",
        row=1,
        cog="Cheers",
        method="menu_entry",
        description="送出一句打氣說話",
    ),
    MenuItem(
        id="cheers_target",
        label="幫人打氣",
        emoji="🙌",
        style="primary",
        layer="home",
        row=1,
        cog="Cheers",
        method="cheer_for_member_entry",
        description="送一句打氣給其他成員",
    ),
    MenuItem(
        id="confession",
        label="無名告白",
        emoji="🕯️",
        style="secondary",
        layer="home",
        row=1,
        cog="Confession",
        method="menu_entry",
        description="匿名投稿",
    ),
    MenuItem(
        id="drink",
        label="調酒",
        emoji="🍹",
        style="success",
        layer="home",
        row=2,
        cog="Drink",
        method="menu_entry",
        description="酒保特選飲品",
    ),
    MenuItem(
        id="drink_gift",
        label="賜酒",
        emoji="🥂",
        style="primary",
        layer="home",
        row=2,
        cog="Drink",
        method="gift_drink_entry",
        description="賜一杯酒給其他成員",
    ),
    MenuItem(
        id="drink_stats",
        label="酒吧紀錄",
        emoji="📊",
        style="secondary",
        layer="home",
        row=2,
        cog="Drink",
        method="stats_entry",
        description="查看自己的酒吧紀錄",
    ),
    MenuItem(
        id="drink_collection",
        label="酒單收藏",
        emoji="🍾",
        style="secondary",
        layer="home",
        row=2,
        cog="Drink",
        method="collection_entry",
        description="查看酒款收藏進度",
    ),
    MenuItem(
        id="drink_leaderboard",
        label="排行榜",
        emoji="🏆",
        style="secondary",
        layer="home",
        row=2,
        cog="Drink",
        method="leaderboard_entry",
        description="查看酒吧排行榜",
    ),
    MenuItem(
        id="daily_bar",
        label="今日任務",
        emoji="📅",
        style="secondary",
        layer="home",
        row=3,
        cog="DailyBar",
        method="menu_entry",
        description="查看今日吧枱任務",
    ),
    MenuItem(
        id="invite",
        label="邀請",
        emoji="🔗",
        style="primary",
        layer="home",
        row=3,
        cog="Menu",
        method="create_invite_link_from_button",
        description="取得社群邀請碼",
    ),
    MenuItem(
        id="instagram",
        label="IG",
        emoji="📸",
        style="secondary",
        layer="home",
        row=3,
        cog="Menu",
        method="open_instagram_from_button",
        description="查看官方 Instagram",
    ),
    MenuItem(
        id="threads",
        label="Threads",
        emoji="🧵",
        style="secondary",
        layer="home",
        row=3,
        cog="Menu",
        method="open_threads_from_button",
        description="查看官方 Threads",
    ),
    MenuItem(
        id="help",
        label="幫助",
        emoji="ℹ️",
        style="secondary",
        layer="home",
        row=4,
        cog="Menu",
        method="open_help_from_button",
        description="使用說明",
    ),
    MenuItem(
        id="admin_tool",
        label="Admin Tool",
        emoji="🛠️",
        style="danger",
        layer="home",
        row=4,
        cog="Menu",
        method="open_admin_tool_from_button",
        admin_only=True,
        description="管理工具",
    ),
]


PREVIOUS_QUICK_MENU_ITEMS: list[MenuItem] = [
    MenuItem("drink", "飲一杯", "🍹", "success", "quick", 0, "Drink"),
    MenuItem("drink_gift", "請人飲", "🥂", "primary", "quick", 0, "Drink", "gift_drink_entry"),
    MenuItem("squad_plans", "約一局", "📅", "primary", "quick", 1, "SquadPlans"),
    MenuItem("tempvc", "小隊 call", "🎧", "primary", "quick", 1, "TempVC"),
    MenuItem("tempvc_control", "小隊 call 控制", "🎛️", "secondary", "quick", 3, "TempVC", "open_control_panel_from_menu"),
    MenuItem("squad_subscriptions", "我的組隊通知", "🔔", "secondary", "quick", 3, "SquadCards"),
    MenuItem("invite", "邀請朋友", "🔗", "primary", "quick", 3, "Invites"),
    MenuItem("home_menu", "更多玩法", "🍸", "secondary", "quick", 4, "Menu", "open_home_menu_from_button"),
    MenuItem("language", "語言設定", "🌐", "secondary", "quick", 4, "LanguagePreferences", "menu_entry"),
    MenuItem("daily_bar", "今日小任務", "📅", "secondary", "quick", 2, "DailyBar"),
    MenuItem("community_rank", "我的會員卡", "🎖️", "secondary", "quick", 2, "CommunityLevels"),
]

LEGACY_QUICK_MENU_ITEMS += PREVIOUS_QUICK_MENU_ITEMS

RETIRED_QUICK_MENU_ITEMS: list[MenuItem] = [
    MenuItem("squad_plans", "搵隊友／約局", "🎮", "primary", "quick", 0, "SquadPlans"),
    MenuItem("tempvc", "開房／房控", "🎧", "primary", "quick", 0, "TempVC"),
    MenuItem("guild_cards", "公會卡", "🪪", "secondary", "quick", 0, "CommunityDirectory"),
    MenuItem("community_rank", "我的會員卡", "🎖️", "secondary", "quick", 1, "CommunityLevels"),
    MenuItem("rankings", "排行榜", "🏆", "secondary", "quick", 1, "Menu", "open_rankings_menu"),
    MenuItem("daily_bar", "今日小任務", "📅", "secondary", "quick", 1, "DailyBar"),
    MenuItem("drink", "飲一杯", "🍹", "success", "quick", 2, "Drink"),
    MenuItem("drink_gift", "請人飲", "🥂", "primary", "quick", 2, "Drink", "gift_drink_entry"),
    MenuItem("social", "社群互動", "🙌", "secondary", "quick", 2, "Menu", "open_social_menu"),
    MenuItem("news", "遊戲情報", "📰", "secondary", "quick", 3, "RSSDelivery"),
    MenuItem("info", "偏好同設定", "⚙️", "secondary", "quick", 3, "Menu", "open_info_menu"),
    MenuItem("support", "搵 Helper", "🛟", "secondary", "quick", 3, "Menu", "open_support_menu"),
    MenuItem("club_games", "俱樂部遊戲", "🎲", "primary", "quick", 4, "DailyCheckin", "games_entry"),
    MenuItem("admin_tool", "管理工具", "🛠️", "secondary", "quick", 4, "Menu", "open_admin_tool_from_button", admin_only=True),
]

LEGACY_QUICK_MENU_ITEMS += RETIRED_QUICK_MENU_ITEMS

QUICK_MENU_ITEMS: list[MenuItem] = [
    MenuItem("squad_plans", "搵隊友／約局", "🎮", "primary", "quick", 0, "SquadPlans"),
    MenuItem("tempvc", "開房／房控", "🎧", "primary", "quick", 0, "TempVC"),
    MenuItem("tonight", "今晚有空", "🌙", "primary", "quick", 0, "SquadPlans", "tonight_entry"),
    MenuItem("guild_cards", "公會列表", "🪪", "secondary", "quick", 1, "CommunityDirectory"),
    MenuItem("entertainment", "俱樂部娛樂", "🎲", "primary", "quick", 1, "Menu", "open_entertainment_menu"),
    MenuItem("records", "會員中心", "🎖️", "secondary", "quick", 1, "Menu", "open_records_menu"),
    MenuItem("news", "遊戲情報", "📰", "secondary", "quick", 2, "RSSDelivery"),
    MenuItem("social", "社群資訊", "ℹ️", "secondary", "quick", 2, "Menu", "open_social_menu"),
    MenuItem("menu_search", "搜尋功能", "🔎", "secondary", "quick", 2, "Menu", "open_search_from_button"),
    MenuItem("club_hub", "我的俱樂部", "🧭", "primary", "quick", 3, "Menu", "club_hub_entry"),
    MenuItem("support", "搵 Helper", "🛟", "secondary", "quick", 3, "Menu", "open_support_menu"),
    MenuItem("info", "偏好同設定", "⚙️", "secondary", "quick", 3, "Menu", "open_info_menu"),
    MenuItem("intro", "第一次使用？", "👋", "secondary", "quick", 4, "Menu", "intro_entry"),
    MenuItem("admin_tool", "管理工具", "🛠️", "secondary", "quick", 4, "Menu", "open_admin_tool_from_button", admin_only=True),
]

PREVIOUS_HOME_MENU_ITEMS: list[MenuItem] = [
    MenuItem("quick_bar", "返回吧枱", "⬅️", "secondary", "home", 0, "Menu", "open_main_menu"),
    MenuItem("drink_collection", "我的收藏", "🍾", "primary", "home", 0, "Drink", "collection_entry"),
    MenuItem("daily_bar", "今日小任務", "📅", "secondary", "home", 0, "DailyBar"),
    MenuItem("community_rank", "我的會員卡", "🎖️", "secondary", "home", 0, "CommunityLevels"),
    MenuItem("cheers", "打氣", "🎉", "success", "home", 1, "Cheers"),
    MenuItem("cheers_target", "幫人打氣", "🙌", "primary", "home", 1, "Cheers", "cheer_for_member_entry"),
    MenuItem("invite", "邀請朋友", "🔗", "secondary", "home", 2, "Menu", "create_invite_link_from_button"),
    MenuItem("instagram", "IG", "📸", "secondary", "home", 2, "Menu", "open_instagram_from_button"),
    MenuItem("threads", "Threads", "🧵", "secondary", "home", 2, "Menu", "open_threads_from_button"),
    MenuItem("help", "幫助", "ℹ️", "secondary", "home", 3, "Menu", "open_help_from_button"),
    MenuItem("community_leaderboard", "等級總榜", "🏆", "secondary", "home", 3, "CommunityLevels", "leaderboard_entry"),
    MenuItem("community_weekly", "本週排名", "📅", "secondary", "home", 3, "CommunityLevels", "weekly_entry"),
    MenuItem("admin_tool", "管理工具", "🛠️", "danger", "home", 4, "Menu", "open_admin_tool_from_button", admin_only=True),
]

# Keep every previously posted home button routable after reorganising the menu.
LEGACY_HOME_MENU_ITEMS += PREVIOUS_HOME_MENU_ITEMS

RETIRED_HOME_MENU_ITEMS: list[MenuItem] = [
    MenuItem("invite", "邀請朋友", "🔗", "primary", "home", 0, "Invites"),
    MenuItem("records", "我的紀錄", "🎖️", "primary", "home", 0, "Menu", "open_records_menu"),
    MenuItem("rankings", "社群排行", "🏆", "secondary", "home", 0, "Menu", "open_rankings_menu"),
    MenuItem("social", "社群互動", "🙌", "secondary", "home", 1, "Menu", "open_social_menu"),
    MenuItem("info", "資訊與設定", "ℹ️", "secondary", "home", 1, "Menu", "open_info_menu"),
    MenuItem("daily_bar", "今日小任務", "📅", "secondary", "home", 1, "DailyBar"),
    MenuItem("quick_bar", "返回吧枱", "🍸", "secondary", "home", 2, "Menu", "open_main_menu"),
    MenuItem("admin_tool", "管理工具", "🛠️", "secondary", "home", 2, "Menu", "open_admin_tool_from_button", admin_only=True),
]

LEGACY_HOME_MENU_ITEMS += RETIRED_HOME_MENU_ITEMS

HOME_MENU_ITEMS = [replace(item, layer="home") for item in QUICK_MENU_ITEMS]

SECTION_MENU_ITEMS: dict[str, list[MenuItem]] = {
    "entertainment": [
        MenuItem("daily_bar", "今日小任務", "📅", "secondary", "entertainment", 0, "DailyBar"),
        MenuItem("bar_order", "吧枱排單 (Beta)", "🧩", "secondary", "entertainment", 0, "DailyCheckin", "bar_order_entry"),
        MenuItem("club_games", "買大細／圍骰", "🎲", "primary", "entertainment", 1, "DailyCheckin", "games_entry"),
        MenuItem("blackjack", "21 點 Blackjack", "🃏", "primary", "entertainment", 1, "DailyCheckin", "blackjack_entry"),
        MenuItem("dice_duel", "鬥大點數", "⚔️", "primary", "entertainment", 1, "DailyCheckin", "duels_entry"),
        MenuItem("drink", "飲一杯", "🍹", "success", "entertainment", 2, "Drink"),
        MenuItem("drink_gift", "請人飲", "🥂", "primary", "entertainment", 2, "Drink", "gift_drink_entry"),
        MenuItem("cheers", "加油", "🎉", "success", "entertainment", 3, "Cheers"),
        MenuItem("cheers_target", "幫人加油", "🙌", "primary", "entertainment", 3, "Cheers", "cheer_for_member_entry"),
        MenuItem("confession", "無名告白", "🕯️", "secondary", "entertainment", 4, "Confession"),
    ],
    "records": [
        MenuItem("community_rank", "我的會員卡", "🎖️", "secondary", "records", 0, "CommunityLevels"),
        MenuItem("rankings", "排行榜", "🏆", "secondary", "records", 0, "Menu", "open_rankings_menu"),
        MenuItem("anniversary", "我的入會紀念", "🎂", "secondary", "records", 2, "Menu", "anniversary_entry"),
        MenuItem("card_style", "會員卡設計", "🎨", "secondary", "records", 1, "CommunityLevels", "card_style_entry"),
        MenuItem("weekly_recap", "每週俱樂部回顧", "📸", "secondary", "records", 0, "Menu", "weekly_recap_entry"),
        MenuItem("drink_collection", "我的收藏", "🍾", "primary", "records", 1, "Drink", "collection_entry"),
        MenuItem("drink_stats", "酒吧紀錄", "📊", "secondary", "records", 1, "Drink", "stats_entry"),
        MenuItem("titles", "我的稱號", "🏅", "secondary", "records", 2, "TitleRoles"),
    ],
    "rankings": [
        MenuItem("invite_leaderboard", "邀請排行榜", "🤝", "secondary", "rankings", 1, "Invites", "leaderboard_entry"),
        MenuItem("invite_mine", "我的邀請成果", "🔗", "secondary", "rankings", 1, "Invites", "mine_entry"),
        MenuItem("community_leaderboard", "等級總榜", "🏆", "secondary", "rankings", 0, "CommunityLevels", "leaderboard_entry"),
        MenuItem("community_weekly", "本週排名", "📅", "secondary", "rankings", 0, "CommunityLevels", "weekly_entry"),
        MenuItem("drink_leaderboard", "酒吧排行榜", "🍸", "secondary", "rankings", 1, "Drink", "leaderboard_entry"),
    ],
    "social": [
        MenuItem("invite", "邀請朋友", "🔗", "primary", "social", 0, "Invites"),
        MenuItem("instagram", "IG", "📸", "secondary", "social", 0, "Menu", "open_instagram_from_button"),
        MenuItem("threads", "Threads", "🧵", "secondary", "social", 0, "Menu", "open_threads_from_button"),
        MenuItem("help", "使用說明", "ℹ️", "secondary", "social", 1, "Menu", "open_help_from_button"),
    ],
    "info": [
        MenuItem("squad_subscriptions", "我的組隊通知", "🔔", "secondary", "info", 1, "SquadCards"),
        MenuItem("news_channels", "顯示新聞頻道", "📰", "secondary", "info", 2, "RSSDelivery", "channel_preferences_entry"),
        MenuItem("intelligence_settings", "情報設定", "⚙️", "secondary", "info", 2, "RSSDelivery", "settings_entry"),
        MenuItem("language", "語言設定", "🌐", "secondary", "info", 0, "LanguagePreferences", "menu_entry"),
        MenuItem("customize", "自選頻道與身份", "⚙️", "secondary", "info", 0, "Menu", "open_customize_menu"),
    ],
}
for section, items in SECTION_MENU_ITEMS.items():
    items.append(MenuItem("quick_bar", "返回主選單", "🍸", "secondary", section, 4, "Menu", "open_main_menu"))



# Dispatch IDs on previously sent subsection panels after moving their actions.
RETIRED_SECTION_ITEMS: dict[str, list[MenuItem]] = {
    "rankings": [
        MenuItem("invite", "邀請朋友", "🔗", "primary", "rankings", 0, "Invites"),
    ],
    "entertainment": [],
    "social": [
        MenuItem("cheers", "打氣", "🎉", "success", "social", 0, "Cheers"),
        MenuItem("cheers_target", "幫人打氣", "🙌", "primary", "social", 0, "Cheers", "cheer_for_member_entry"),
        MenuItem("confession", "無名告白", "🕯️", "secondary", "social", 1, "Confession"),
        MenuItem("squad_subscriptions", "我的組隊通知", "🔔", "secondary", "social", 1, "SquadCards"),
    ],
    "info": [
        MenuItem("news", "我的情報", "📰", "primary", "info", 2, "RSSDelivery", "menu_entry"),
        MenuItem("invite", "邀請朋友", "🔗", "secondary", "info", 0, "Menu", "create_invite_link_from_button"),
        MenuItem("instagram", "IG", "📸", "secondary", "info", 1, "Menu", "open_instagram_from_button"),
        MenuItem("threads", "Threads", "🧵", "secondary", "info", 1, "Menu", "open_threads_from_button"),
        MenuItem("help", "使用說明", "ℹ️", "secondary", "info", 3, "Menu", "open_help_from_button"),
    ],
    "records": [
    ],
}
for section, items in RETIRED_SECTION_ITEMS.items():
    items.append(MenuItem("home_menu", "返回主選單", "🍸", "secondary", section, 4, "Menu", "open_main_menu"))


ADMIN_MENU_ITEMS: list[MenuItem] = [
    MenuItem("admin_squad_assistant", "組隊助手", "🧩", "secondary", "admin", 3, "Menu", "admin_squad_assistant_from_button", admin_only=True),
    MenuItem("admin_coins", "調整俱樂部幣", "🪙", "secondary", "admin", 3, "DailyCheckin", "admin_coins_entry", admin_only=True),
    MenuItem("squad_test", "組隊卡測試", "🧪", "secondary", "admin", 3, "SquadCards", "test_entry", admin_only=True),
    MenuItem("stream_admin", "直播名單", "📺", "secondary", "admin", 3, "StreamAlerts", admin_only=True),
    MenuItem("platform_invites", "平台邀請連結", "🔗", "secondary", "admin", 3, "Invites", "platform_entry", admin_only=True),
    MenuItem("community_outcomes", "社群成效", "📊", "secondary", "admin", 2, "CommunityOutcomes", admin_only=True),
    MenuItem("permission_audit", "權限審核", "🔍", "secondary", "admin", 2, "PermissionAudit", admin_only=True),
    MenuItem("title_roles_admin", "稱號管理", "🏅", "secondary", "admin", 2, "TitleRoles", "admin_entry", admin_only=True),
    MenuItem("bot_health", "系統狀態", "🩺", "secondary", "admin", 2, "BotHealth", admin_only=True),
    MenuItem("community_levels_admin", "等級管理", "🎖️", "secondary", "admin", 2, "CommunityLevels", "admin_entry", admin_only=True),
    MenuItem(
        id="home_menu",
        label="返回主選單",
        emoji="⬅️",
        style="secondary",
        layer="admin",
        row=0,
        cog="Menu",
        method="open_home_menu_from_button",
        description="返回吧枱主頁",
    ),
    MenuItem(
        id="admin_stats",
        label="Stats",
        emoji="📊",
        style="primary",
        layer="admin",
        row=0,
        cog="Menu",
        method="admin_stats_from_button",
        admin_only=True,
        description="查看 Community Bot 使用數據",
    ),
    MenuItem(
        id="admin_reload",
        label="Reload",
        emoji="🔄",
        style="primary",
        layer="admin",
        row=0,
        cog="Menu",
        method="admin_reload_from_button",
        admin_only=True,
        description="重載所有 cogs",
    ),
    MenuItem(
        id="admin_roles",
        label="Role Tools",
        emoji="🎭",
        style="primary",
        layer="admin",
        row=1,
        cog="Menu",
        method="admin_role_tools_from_button",
        admin_only=True,
        description="角色管理工具",
    ),
    MenuItem(
        id="admin_game_tools",
        label="Game Tools",
        emoji="🎮",
        style="primary",
        layer="admin",
        row=1,
        cog="Menu",
        method="admin_game_tools_from_button",
        admin_only=True,
        description="建立全新遊戲或新增遊戲版本",
    ),
    MenuItem(
        id="admin_update_publisher",
        label="Update Publisher",
        emoji="📣",
        style="success",
        layer="admin",
        row=1,
        cog="Menu",
        method="admin_update_publisher_from_button",
        admin_only=True,
        description="建立及發佈功能／遊戲更新公告",
    ),
    MenuItem(
        id="admin_ping",
        label="Ping",
        emoji="🏓",
        style="secondary",
        layer="admin",
        row=1,
        cog="Menu",
        method="admin_ping_from_button",
        admin_only=True,
        description="Bot latency",
    ),
    MenuItem(
        id="admin_vc_teardown",
        label="VC Teardown",
        emoji="🧹",
        style="danger",
        layer="admin",
        row=1,
        cog="Menu",
        method="admin_vc_teardown_from_button",
        admin_only=True,
        description="列出並刪除 Bot Temp VC",
    ),
]


MENU_ITEMS_BY_LAYER: dict[MenuLayer, list[MenuItem]] = {
    "quick": QUICK_MENU_ITEMS,
    "home": HOME_MENU_ITEMS,
    "admin": ADMIN_MENU_ITEMS,
    **SECTION_MENU_ITEMS,
}


def get_menu_items(layer: MenuLayer) -> list[MenuItem]:
    return list(MENU_ITEMS_BY_LAYER[layer])
