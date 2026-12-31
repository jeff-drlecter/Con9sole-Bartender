import os
from typing import List, Optional

# Fixed UTC Unix timestamp. Missing or malformed configuration disables the trial.
FC_WELCOME_PILOT_CHANNEL_ID = 1564314780989268048  # FC 吹水組隊
_fc_start = os.getenv("FC_WELCOME_PILOT_START", "").strip()
FC_WELCOME_PILOT_START = int(_fc_start) if _fc_start.isascii() and _fc_start.isdecimal() and len(_fc_start) <= 10 else 0

# Requires the privileged Presence Intent in the Developer Portal before rollout.
GAME_DISCOVERY_ENABLED = os.getenv("GAME_DISCOVERY_ENABLED") == "1"

# Require one exact text-channel match in GUILD_ID, never a thread or name fragment.
GAME_ID_REGISTRATION_CHANNEL = "留game-tag（非聊天）🆔"

# ====== 伺服器 / 模板設定 ======
GUILD_ID: int = 626378673523785731                     # 伺服器 ID
DAILY_CHECKIN_CHANNEL_ID: int = 1577421807307325543    # 每日簽到-俱樂部娛樂
COMMUNITY_DIRECTORY_SHARED_CHANNEL_IDS = frozenset({DAILY_CHECKIN_CHANNEL_ID})
SQUAD_TEST_CHANNEL_ID: int = 1564479770014785577       # 功能測試區的體驗交流
# Optional, explicitly approved layout only. Never populated from Discord names.
CENTRAL_GAME_LAYOUT = os.getenv("CENTRAL_GAME_LAYOUT", "").strip()
# Optional [original public category, original voice hub, reviewed overwrite digest].
PUBLIC_VOICE_LAYOUT = os.getenv("PUBLIC_VOICE_LAYOUT", "").strip()
TEMPLATE_CATEGORY_ID: int = 1417446665626849343        # 模板 Category
TEMPLATE_FORUM_ID: Optional[int] = 1417446670526058519 # 可選；用作複製 forum tags

# Read-only guild inventory verified 2026-12-12. Real game guide forums only;
# template, ordinary forums and private/text-channel threads never earn this bonus.
GAME_GUIDE_FORUM_IDS = frozenset({
    1279351621951819828,  # FC25
    1395300800527597639,  # FC26
    1409812216118509578,  # Delta Force
    1415844395252584519,  # NBA2K26
    1433362448169304204,  # BF6
    1440622026199928893,  # Where Winds Meet
    1460576870939627645,  # GTA V
    1464858715248132129,  # Apex
    1464936659081629717,  # Monster Hunter Wilds
    1520417922873561169,  # GTA VI
    1548979284763344926,  # NBA2K27
    1550132905802469387,  # FC27
    1580883424162480278,  # TFT
})

CATEGORY_NAME_PATTERN = "{game}"   # 新分區命名
ROLE_NAME_PATTERN = "{game}"       # 新角色命名
ADMIN_ROLE_IDS: List[int] = []      # 額外管理角色（可留空）

# Admin / Helper 權限設定
HELPER_ROLE_NAMES: List[str] = ["helpers"]
HELPER_ROLE_IDS: List[int] = [1279071042249162856]
MOD_ROLE_ID: int = 626379227473903632

# 後備頻道
FALLBACK_CHANNELS = {}

# 臨時語音房設定
VERIFIED_ROLE_ID: int = 1279040517451022419
TEMP_VC_EMPTY_SECONDS: int = 120
TEMP_VC_HUB_NAME: str = "開一個小隊 call"

TEMP_VC_PREFIX: str = "小隊call •"   # 👈 有空格 + 點
TEMP_VC_SWEEP_SECONDS: int = 300
TEMP_VC_DEFAULT_USER_LIMIT: int = 32

# Dedicated Discord IDs for the two new, otherwise permissionless star roles.
MEMBER_STAR_ADDITIONS = {
    250: 1579450646422360116,
    350: 1579450649484202057,
}
VC_LIMIT_LEVEL_ROLE_IDS = {
    1322902894269435946,  # Lv15
    1322903114696622122,  # Lv30
    1363122213200335089,  # Lv50
    1363122446588313625,  # Lv100
    1363122103116632196,  # Lv150
    1322902994165043300,  # Lv200
    1363120019973603339,  # Lv300
    1322902945506922556,  # Lv400
    *MEMBER_STAR_ADDITIONS.values(),
}

VC_LIMIT_USER_COOLDOWN_SECONDS = 30
VC_LIMIT_CHANNEL_COOLDOWN_SECONDS = 30
VC_LIMIT_MIN = 1
VC_LIMIT_MAX = 99

# social media link
SOCIAL_INSTAGRAM_URL = "https://www.instagram.com/con9sole/"
SOCIAL_THREADS_URL = "https://threads.net/con9sole"

# 歡迎訊息頻道 ID
WELCOME_CHANNEL_ID: int = 1010456227769229355
PLAYTEST_FORUM_ID: int = 1279353169671098408
PLAYTEST_ROLE_ID: int = 1574308758182699109
GAME_DEV_ROLE_ID: int = 1574304000587857930
PUBLIC_CHAT_CHANNEL_ID: int = 1013033957383741542
RULES_CHANNEL_ID: int   = 1278976821710426133
GUIDE_CHANNEL_ID: int   = 1570030381133205534
LEGACY_GAME_GUIDE_ID: int = 1279074807685578885
SUPPORT_CHANNEL_ID: int = 1364215234717548594
LEVEL_CHECK_CHANNEL_ID: int = 1322906362765770863
INVITE_CHANNEL_ID: int = 1278976821710426133

# Logging 頻道
LOG_CHANNEL_ID: int = 1401346745346297966

# 更新公告頻道；填入文字／公告頻道 ID 後才可由 Update Publisher 發佈。
ANNOUNCEMENT_CHANNEL_ID: int = 1282627023625261076

# Token（由環境變數注入）
TOKEN = os.getenv("DISCORD_BOT_TOKEN")

# Explicit, reviewed IDs only: optional migration of pre-v1 temporary rooms.
# Never infer ownership from a room name. Clear after the migration release.
TEMP_VC_LEGACY_CHANNEL_IDS: List[int] = []
