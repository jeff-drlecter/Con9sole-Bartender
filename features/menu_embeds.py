from __future__ import annotations

import random

import discord

import config
from features.menu_helpers import MENU_COLOR, apply_bartender_thumbnail

COMMUNITY_NAME = getattr(config, "COMMUNITY_NAME", "Con9sole Community")

PUBLIC_DISCUSSION_TIPS = (
    "想關注或分享寵物大小事？",
    "想分享最近聽到的音樂？",
    "想討論正在追看的電視劇？",
    "想分享電影、飲食或生活話題？",
)


def _public_discussion_tip() -> str:
    return random.choice(PUBLIC_DISCUSSION_TIPS)


def build_quick_bar_embed(user: discord.abc.User, *, copy_preset: str = "standard") -> discord.Embed:
    description = "「今晚有空」可私下查看還有名額的約局，不會自動報名或通知隊友。組隊通知與語言可在「偏好與設定」調整。"
    if copy_preset == "compact":
        description = "「今晚有空」可私下查看約局，不會自動報名或通知隊友。"
    elif copy_preset == "guide":
        description = "「今晚有空」可私下查看還有名額的約局，不會自動報名或通知隊友。想參加，請到約局原卡報名。"
    return discord.Embed(
        title="🍸 Con9sole 吧枱",
        description=description,
        color=MENU_COLOR,
    )


def build_main_menu_embed(user: discord.abc.User) -> discord.Embed:
    return build_quick_bar_embed(user)


def build_help_embed(user: discord.abc.User) -> discord.Embed:
    from features.language_preferences import language
    from core.newcomer_routes import private_intake
    if language(user) == "hk":
        description = (
            "🎮 **搵隊友／約局**　即玩、預約或睇現有約局。開房同房控用「開房／房控」。\n"
            "🪪 **公會列表**　揀公會睇聯絡人；Helper 可以建立或修改有效卡。\n"
            "🎖️ **會員中心**　睇會員卡、排行榜、酒吧紀錄、收藏同稱號。\n"
            "🎲 **俱樂部娛樂**　今日小任務、買大細／圍骰、21 點、鬥大點數、飲酒、加油同無名告白。\n"
            "ℹ️ **社群資訊**　邀請朋友、IG、Threads、使用說明同綜合閒聊入口。\n"
            "⚙️ **偏好同設定**　入「我的組隊通知」管理本局提醒同遊戲訂閱，亦可改語言、遊戲身份同情報偏好。\n"
            + ("🛟 **搵 Helper**　私下填寫求助、舉報或建議，提交先通知 Helper。"
               if private_intake() else "🛟 **搵 Helper**　取得求助頻道連結。請勿公開敏感資料。")
        )
    else:
        description = (
            "🎮 **找隊友／約局**　現在玩、預約或瀏覽現有約局。「開房／房控」可建立或管理語音房。\n"
            "🪪 **公會列表**　選擇公會查看聯絡人；Helper 可以建立或修改有效卡。\n"
            "🎖️ **會員中心**　查看會員卡、排行榜、酒吧紀錄、收藏與稱號。\n"
            "🎲 **俱樂部娛樂**　每日小任務、猜大小／圍骰、21 點、鬥大點數、喝酒、加油與匿名告白。\n"
            "ℹ️ **社群資訊**　邀請朋友、IG、Threads、使用說明與公開討論區。\n"
            "⚙️ **偏好與設定**　在「我的組隊通知」管理本局提醒與遊戲訂閱，亦可調整語言、遊戲身分組與情報偏好。\n"
            + ("🛟 **聯絡 Helper**　私下填寫求助、舉報或建議，提交後才會通知 Helper。"
               if private_intake() else "🛟 **聯絡 Helper**　取得求助頻道連結。請勿公開敏感資料。")
        )
    return discord.Embed(title="ℹ️ 使用說明", description=description, color=MENU_COLOR)


def build_admin_tool_embed(user: discord.abc.User) -> discord.Embed:
    from core.permissions import can_use_staff_tool
    entries = [
        ("community_outcomes", "📈 社群成效 — 約局開局、觀測參與及資料缺漏"),
        ("squad_test", "🧪 組隊卡測試 — 只在功能測試區執行"),
        ("stream_admin", "📺 直播名單 — 直播主、檢查頻率及通知設定"),
        ("permission_audit", "🔍 權限審核 — 查看權限差異及審核結果"),
        ("admin_squad_assistant", "🧩 組隊助手 — 管理字眼及私人試句"),
        ("admin_coins", "🪙 調整俱樂部幣 — 預覽並確認單一會員的加幣或扣幣"),
        ("community_levels_admin", "🎖️ 等級管理 — 計分、角色及等級設定"),
        ("title_roles_admin", "🏅 稱號管理 — 綁定 Role 及全員同步"),
        ("bot_health", "🩺 系統狀態 — 查看計分循環及待查通知"),
        ("admin_stats", "📊 Stats — Bot 使用數據"),
        ("admin_reload", "🔄 Reload — 重載 Bot 模組"),
        ("admin_roles", "🎭 Role Tools — 角色查閱及授權範圍內操作"),
        ("admin_game_tools", "🎮 Game Tools — 遊戲專區設定"),
        ("admin_update_publisher", "📣 Update Publisher — 草擬及發佈公告"),
        ("admin_ping", "🏓 Ping — Bot 回應時間"),
        ("admin_vc_teardown", "🧹 VC Teardown — 管理 Bot 臨時語音房"),
    ]
    embed = discord.Embed(
        title="🛠️ 管理及協助工具",
        description="\n".join(text for key, text in entries if can_use_staff_tool(user, key))
        + "\n\n⬅️ 返回主選單",
        color=MENU_COLOR,
    )
    embed.set_footer(text="Admin 工具只限授權成員使用。")
    return embed


def build_section_embed(section: str) -> discord.Embed:
    title, description = {
        "entertainment": ("🎲 俱樂部娛樂", "今日小任務、吧枱排單 (Beta)、買大細／圍骰、21 點、鬥大點數、飲一杯、請人飲、加油及無名告白。\n🍹 自己飲每日首杯免費，之後每杯 5 俱樂部幣。賜酒免費不限杯數。"),
        "records": ("🎖️ 會員中心", "查看會員卡、每週回顧、入會紀念與收藏紀錄。"),
        "rankings": ("🏆 排行榜", "等級、每週參與、邀請朋友與酒吧收藏排行榜。"),
        "social": ("ℹ️ 社群資訊", "邀請朋友、開啟直播中心、瀏覽 IG 與 Threads，或查看使用說明與公開討論區。"),
        "info": ("⚙️ 偏好同設定", "語言、遊戲身份與頻道、組隊通知及新聞偏好。"),
    }[section]
    return discord.Embed(title=title, description=description, color=MENU_COLOR)
