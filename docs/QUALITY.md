# 功能地圖與離線驗證

先由出問題嘅使用者動作查入口、狀態擁有者同對應測試。改一個功能時先跑該組，交 PR 時跑全套。以下路徑均相對於 repository 根目錄。

| 要驗證嘅行為 | 先睇邊度 | 測試組 |
| --- | --- | --- |
| 歡迎卡「認識助手」、主選單「第一次使用？」及指南 | `features/assistant_intro.py` 私人導覽及公開版面，`cogs/member_entry.py` 核對原有指南，`cogs/menu.py` 註冊持久按鈕 | `members` |
| 我的俱樂部、首局指南、固定小隊、本月精華及試玩 | `features/club_hub.py` 入口、`club_squad.py` 及 `club_squad_store.py` 處理小隊、`club_showcase.py` 僅連回現有論壇 | `members` |
| 即時看板及活動提案 | `features/club_live.py` 依原卡與語音權限推薦，`features/club_events.py` 沿用約局草稿及確認 | `plans` |
| 管理員新人到場及邀請來源 | `features/club_growth.py` 依現有邀請及到場資料生成私人報表 | `growth` |
| 會員、Helper、Admin、私人名單及通知中心 | `core/permissions.py` 分配工具權限，`core/private_source.py` 重查操作者及來源，`features/private_roster_views.py`、`features/notification_center.py` 處理 callback | `members` |
| 語音房、招募卡、足跡卡、舊按鈕重啟後註冊 | `cogs/squad_cards.py` 的 `add_view`、`features/squad_interest.py` 的訂閱及發送收據；歡迎選單另見 `cogs/member_entry.py` | `plans`；歡迎選單見 `tests/test_welcome_verification.py` |
| 預約、加入／退出、發起人通知、Discord Event | `cogs/squad_plans.py` 接互動，`features/squad_plans.py` 的 `PlanBook` 寫 JSON，`features/plan_delivery_ui.py` 接收設定，`features/plan_delivery.py` 管理活動及通知狀態 | `plans` |
| 今晚有空、同遊戲配對、新手友善 | `features/plan_browse_ui.py` 提供香港時間 04:00 前有位約局篩選；只瀏覽不登記。`features/tonight_matching_ui.py` 讓會員選擇遊戲並確認登記，同頻道同遊戲的登記會員可互見，允許撤回並於 04:00 到期。 | `plans` |
| 足跡再約及隊友讚賞 | 從已結束足跡的「本局參與者」開啟。雙方自選再玩後，`features/squad_reunion.py` 可建立私人再約草稿；`features/squad_thanks.py` 與 `features/squad_participants.py` 核實雙方成員與當局來源，只記一次固定讚賞。 | `plans` |
| 每週俱樂部回顧 | `features/club_weekly_recap.py` 於會員要求時提供上一完整香港週、本人仍有權查看來源的足跡。另計有真人到場、來源及語音房對全員與查閱者均可讀的不同公開場次。公共核權逾時或超出上限時標示未知，保留個人回顧。管理員的 D1–D7 再次到場統計另見 `features/observed_returns.py`。 | `growth` |
| 入會周年及會員卡 | `features/member_keepsake.py` 以本次加入日期計算周年（UTC+8；2 月 29 日在平年按 2 月 28 日計）。卡面風格按伺服器及本人儲存。分享預覽沿用下方「訊息 Apps 與會員卡」的查閱版。 | `growth` |
| EXP、排行榜、回鍋、稱號角色 | `features/community_levels.py` 的 SQLite 帳本，`cogs/community_levels.py` 的升級公告，`features/title_roles.py` 及 `cogs/title_roles.py` 的稱號同步 | `growth` |
| 每日簽到、俱樂部幣及靜音回條 | `cogs/daily_checkin.py` 核對簽到頻道及 Verified 身分，`features/daily_checkin.py` 保存每日入帳及買大細每局的結算，會員卡與私人遊戲選單共用餘額；骰局入口見 `features/club_games_ui.py`。21 點的扣注、派彩與恢復由 `features/club_blackjack.py` 處理，私人操作見 `features/club_blackjack_ui.py` | `growth` |
| 香港／台灣語言及中性預設 | `features/language_preferences.py` 從 Discord 身份組讀取偏好，`features/notification_words.py` 管理通知文案 | `locale` |
| 日誌私隱、備份、部署前檢查 | `core/audit_privacy.py`、`core/storage_paths.py`、`scripts/backup_runtime.py`、`scripts/inspect_round_readiness.py` | `runtime` |
| 背景工作、外部 API 及啟動 | `bot.py` 建立 Bot 時傳入已設定嘅 intents，`setup_hook` 載入 cogs 及同步指令。RSS 的 429／退避分別見 `cogs/rss_delivery.py` 及 `core/rss_delivery.py`，直播通知另見 `cogs/stream_alerts.py` | `all`，可先搜尋對應 `tests/test_rss*` 或 `tests/test_stream*` |
| 遊戲官方更新繁中回覆 | `cogs/gta_translation.py` 以原生回覆將公告譯文連回原帖。允許的頻道 ID、共用收據及每月額度見 `core/gta_translation.py`。[操作說明](GTA_TRANSLATION.md) | `python -m unittest discover -s tests -p test_gta_translation.py` |

管理工具的「調整俱樂部幣」在 `features/admin_coin_ui.py` 核對操作者及所選會員，按簽到帳本的可用餘額作私人預覽。確認會重查權限、餘額及 21 點預留款，帳本保存操作者、對象、原因、加減額、時間、前後餘額及收據。重複確認取回同一筆收據。以 `growth` 測試組驗證。

買大細與 21 點在開局交易記錄來源。只有指定伺服器的「每日簽到-俱樂部娛樂」會建立靜音旁觀卡。21 點在其他頻道續玩仍沿用開局時的公開或私人狀態。旁觀卡隱藏餘額及未揭的莊家暗牌，操作留在私人選單。收據及傳送恢復見 `features/club_spectators.py` 及 `tests/test_club_spectators.py`。

主選單的「搜尋功能」從目前的會員選單建立索引，支援港、台用語與常用別名。搜尋只顯示私人操作路徑，不會啟用功能。入口與可見範圍由 `tests/test_member_menu_search.py` 驗證。

21 點的私人操作卡及指定頻道旁觀卡使用 `features/club_table.py` 離線繪製牌桌，只傳入已公開的手牌、明牌點數與暗牌標記。缺少附加檔案權限或繪圖失敗時保留文字，更新原訊息時清除舊圖。只有明確拒絕上載才改用純文字重試，回應不明時不補發。「牌桌示範」使用固定牌序，可試要牌、停牌及重試，不開局、不扣幣、不建立旁觀卡。繪圖同時最多兩張，忙碌時即時保留文字及按鈕。「規則提示」只回覆持牌者，不執行牌局動作。用 `python scripts/verify.py growth` 驗證。

買大細及 21 點結算後的「再玩一局」會重新開啟該遊戲，讓玩家自行選擇下一局注碼。鬥大點數由 `features/club_duel_ui.py` 處理邀請及應邀權限，`features/club_duels.py` 保存邀請與兩名玩家共用的結算收據。兩人各擲一顆六面骰，贏家從另一人取得約定注碼，平手維持原餘額。以 `python scripts/verify.py growth` 驗證重複點擊、逾期及錢包一致性。

## 本機與 CI

FC27、Apex 及其他已核實遊戲的人工更新從 Update Publisher 的版本或日期輸入、私人預覽及校訂開始。以 `python -m unittest discover -s tests -p 'test_*publisher.py' -v` 核對助手發布、權限、原生繁中零翻譯用量及中斷續傳。新增遊戲的官方來源、日期／平台鍵在 `core/reviewed_games.py`。[操作及額度說明](GTA_TRANSLATION.md#fc27-人工輸入更新)

在 Git checkout 使用 Python 3.11 的虛擬環境。首次安裝鎖定依賴後，以下 Python 檢查可以用合成資料離線執行。

```sh
python -m pip install --require-hashes -r requirements.txt
python scripts/verify.py static
python scripts/verify.py plans
python scripts/verify.py map
python scripts/verify.py changed
python scripts/verify.py health
python scripts/verify.py all --jobs 2
```

`map` 由 tests 目錄及現有清單列出模組同測試組，可用 `python scripts/verify.py map | grep health` 快速定位。`changed` 對照本機 origin/main 共同祖先及工作樹（包括未追蹤新增），只供開發期間快速回饋。先更新 origin/main。對應同名測試及所屬組別，遇到共用核心、刪除、無對應檔案或基準不明就跑全套。呢個捷徑唔會分析所有間接依賴。

`health` 涵蓋私人健康頁、資源取樣、SQLite 生命週期同通知處理。交付以全套為準。`all --jobs 2` 喺兩個獨立資料目錄各自探索全套，按模組分工，核對兩份清單同實際執行次數，並列出各組最慢三項。整個 class 略過等造成數量不符會停低，請用 `all` 串行查因。PR 及 main 都保留完整檢查，只有同一 PR 被新提交取代時會取消舊嘅檢查。

`runtime` 包括備份容量唯讀預覽及 PR 驗證腳本嘅失敗情境。PR 最後一步並行跑套件審計同容器檢查，兩邊都要成功。骰仔全部組合測試保留一條空閒 SQLite 連線以減少反覆關閉 WAL，每筆交易仍用獨立連線。重啟、競爭及錯誤回復測試維持原本流程。

將 `plans` 換成表內組名即可縮小測試範圍。`static` 強制重新編譯 Git 追蹤嘅 Python 源碼，將 `SyntaxWarning` 升格成錯誤，並驗證 Codex 配置同測試清單。新增 Python 檔後先 stage，先會納入本機編譯。`all` 再以 unittest discovery 執行整個 `tests/`，包括未列入任何快速組別嘅測試。執行器會建立臨時資料目錄，測試子程序唔繼承主機嘅 Bot Token 或資料庫路徑。

開啟 PR（包括 Draft）或推送新提交到已有 PR 嘅分支，都會自動跑必要檢查 `validate`。未開 PR 時，可以喺 Actions → Python checks → Run workflow 揀分支手動執行。兩種入口都會跑全套測試、鎖檔依賴審計、容器排除私密檔案探針、非 root 身份及掛載卷驗證。Fly 嘅 main 部署流程重用同一 Python 指令，保留機器、持久卷、閒置狀態及備份檢查。正式合併同部署繼續跟原有授權流程。

### 重播四人約局草稿

```sh
python scripts/verify.py draft-replay
```

喺已裝鎖定依賴嘅 Python 3.11 環境執行，需要 Chrome 或 Chromium 產生 PNG。重播會開四人草稿、清空成局門檻、切換報名提醒、重新開啟人數表格，最後取消草稿。成功時應見最高人數仍為 4、門檻留空、自動活動按鈕停用，最後回覆「草稿已取消。」。若步驟斷言失敗，報告會標記「未通過」、保留已擷取嘅步驟，指令以非零狀態退出。

終端會印出今次獨立輸出目錄。開 `replay.png` 可以一次過睇各步畫面，`replay.html` 可放大閱讀，`trace.json` 可比較兩次 SDK 回覆。如要保留喺指定位置，加 `--artifacts-dir <目錄>`，每次會另開子目錄。PR 嘅 **Python checks → Artifacts → plan-draft-replay** 保留證據 14 日。平時跑 `plans` 同 `all` 亦會執行同一組行為檢查，毋須瀏覽器。

重播使用真正嘅 Bot 表格及按鈕 callback、合成會員同模擬 Discord interaction。PNG 由臨時瀏覽器設定檔繪製 SDK 回覆。驗收 Discord 手機／桌面排版、網絡送達或平台權限，需要另行喺已授權測試公會操作。

## 可執行嘅驗收條件

| 操作／故障 | 可核對嘅結果 | 測試檔 |
| --- | --- | --- |
| 清空草稿門檻、發布、有人報名，再重開同一份資料及修改通知 | 空門檻保留；未填過嘅新草稿仍採用原有預設。明確停用嘅活動即使滿人，亦唔會呼叫建立 Event。原有舊格式仍可讀 | `test_plan_delivery.py` |
| 重複報名、退出再加入、建立 Event 超時、程序喺通知發送前後中斷 | 發起人唔會收到同一會員嘅第二次報名通知；結果未明嘅寫入保留待核對，唔會盲目重發 | `test_plan_delivery.py` |
| 同一遊戲切換「下次通知我」／「長期跟局」；切換某一局嘅提醒 | 同一會員同一遊戲只保留 once 或 always 其中一種。某一局嘅提醒同遊戲訂閱則獨立，四種組合都受測。訂閱、可見、被提及及實際到場分開判斷 | `test_squad_interest.py`、`test_private_notification_center.py`、`test_plan_delivery.py` |
| 權限被撤、原訊息失效、Helper 操作 Admin 工具、另一會員開私人頁 | 各 callback 重新驗證，拒絕未授權操作。通知首頁只顯示自己嘅總數；打開遊戲清單先檢查標籤可見性 | `test_staff_boundaries.py`、`test_private_notification_center.py` |
| 回鍋、重送舊 EXP 事件、跨小級或大階梯、稱號同步失敗 | 回鍋按有效角色下限只初始化一次；重大階梯且開啟提醒先容許提及本人；失敗嘅稱號同步保留可重試工作 | `test_level_membership.py`、`test_level_audit.py`、`test_title_roles.py` |
| 重新建構 Cog、保留舊卡；按成員身份組切換語言 | 舊足跡卡重新註冊 persistent view；有相應語言身份組時讀取該偏好，無選擇或衝突時用中性版本 | `test_squad_integration.py`、`test_language_preferences.py`、`test_stage3_wording.py` |

以上測試用真正嘅 Python callbacks、臨時 JSON／SQLite、合成會員及模擬 Discord transport。Discord 客戶端顯示、真實 Gateway 重新派發舊卡、伺服器權限／角色保存、實際通知及平台限流仍須用獨立測試公會及 Bot 驗證。

## 首輪審核紀錄

基線為 `f0383de`。合併入 main 嘅 #207 已有成功嘅 Fly workflow。開始審核時 #203 涉及模型配置，#128／#129 更新 Actions，#127 及 #22 涉及 Python／TwitchIO 升級，另有 issue #197。本輪沿用 Python 3.11、discord.py 2.7.1、TwitchIO 2.8.2 及現有 GitHub 流程。

| 可重現嘅證據 | 影響及今次處理 |
| --- | --- |
| `features/plan_delivery.py:17` 原本將「冇傳參數」同「明確清空」都解成 capacity。三個回歸測試喺舊實作見到數值取代空門檻 | 草稿顯示同已儲存設定可以唔一致。由共用 API 區分兩種輸入，令建立、修改及重載保留使用者選擇。歷史數值無法還原原意，故無批量改寫 |
| `features/notification_center.py` 的 `show_center` 原本為首頁數量逐個查遊戲卡。兩個本人訂閱嘅 fixture 量到兩次查卡 | 減少每次開首頁對 Discord 嘅讀取。修正後同一 fixture 零次查遊戲卡、兩次核對首頁來源；詳細清單保留即時權限檢查。未量度正式流量或 429 次數 |
| `tests/test_community_outcomes.py:33` 等七處用字串常量作 `is None` 判斷。舊編譯步驟成功，新嘅嚴格編譯可指出檔案同行號。原有 `core/storage_paths.py` 亦會接受環境指定資料庫路徑 | 修正 fixture，將嚴格編譯、環境隔離及完整 discovery 接入原有 PR 與部署前檢查；無新增依賴。無證據顯示舊測試曾寫入正式資料 |

## 下一階段

| 優先度 | 根據、工作及驗收 | 成本／收益 |
| --- | --- | --- |
| Critical | 今次抽查、回歸及權限測試未證實有越權或私隱外洩 | 如有新證據，優先重現及修正 |
| High | `features/notification_center.py` 的 `game_rows` 仍會為詳細清單處理全部訂閱，每項最多檢查 20 張卡。測量多頁合成資料嘅 REST 次數，再將可見性檢查限於當頁；翻頁同撤權測試須通過 | 中／減少高訂閱量時等待及限流風險 |
| Medium | `bot.py` 的 `setup_hook` 會記錄 guild 指令同步例外，但可繼續啟動。加模擬同步失敗測試及健康狀態，區分指令同步失敗同 Bot 可連線 | 中／更快發現選單與註冊版本不一致 |
| Low | `docs/COMMUNITY_LEVELS.md:67` 寫離會保留 XP，容易同現行回鍋初始化規則混讀。按 `test_level_membership.py` 核對並標出歷史規則及適用版本 | 低／避免下一次修改採用過時規格 |

## 會員體驗準則

Con9sole 的初心是連結玩家，讓第一次來的人找到玩伴，也讓打過一局的人願意再約。設計會員功能時，按實際操作檢視以下六點。

| 原則 | 驗收時從玩家角度問 |
| --- | --- |
| 方便 | 手機上可否從當前卡片直接進入下一步？返回或重新整理能否保留有用的選擇？ |
| 清晰 | 我能否分辨招募中、已滿、已結束和暫時讀取失敗？按下按鈕前，是否知道誰會看到、誰會收到通知？ |
| 有利社群發展 | 功能有沒有幫玩家找到合適隊友、再次相約，或讓開發者獲得試玩回饋？成效可先看匿名彙總的成局及再次參與情況，不為此新增個人追蹤。 |
| 貼心 | 沒有合適的局、權限被收回或操作失敗時，是否提供可行下一步？提醒由會員選擇，可隨時取消。 |
| 專業 | 遊戲專名、平台、模式、時區及數值是否準確？公開文字採中性繁中，私人回覆依會員語言偏好。 |
| 兼顧成熟電競玩家與新手 | 熟手能否快速篩選遊戲、模式、時間及空位？第一次使用的人能否在不懂術語的情況下完成同一流程？社群等級不等於競技實力。 |

以真實城市或地標為背景的俱樂部插圖，應自然融入香港與台灣兩地元素。創意風景可依場景自由選擇氣氛，例如用溫暖夕色迎接新人，用霓虹燈光營造街機感。

歡迎卡使用 8:1 窄橫幅。保留驗證用的首行，接著提示確認守則、驗證、找隊友及求助。詳細說明放在私人導覽或固定入口。私人主選單、俱樂部娛樂、社群資訊及會員名片繼續共用 `features/card_art.py` 的 4:1 小橫幅。選圖時先考慮玩家要做的下一步：牌局以牌面為主，招募卡先顯示時間、空位及加入按鈕，設定、確認與錯誤訊息保留簡短文字。狀態、金額及操作應可單憑文字讀懂。新增卡面時檢查手機截圖、圖片替代文字、無附件權限時的顯示，以及返回選單後會否殘留上一頁的圖片。

例如，玩家打開約局清單後，先看清楚哪些局仍在招募。可以篩選或私下挑選一局，看到時間和模式，再由本人到原卡決定是否報名。沒有合適的局時，可清除篩選或自行發起。重現過的錯誤加入相應測試，另行記錄真人介面尚未驗證的部分。

### 歡迎卡與私人即時看板

- 由歡迎卡開啟時，先以私人回覆顯示看板。使用原有按鈕 ID，重新整理或切換篩選只更新私人訊息。共用卡用中性繁中，私人操作依語境偏好顯示。選擇衝突時使用中性繁中。
- 分區、遊戲角色只影響順序。以遊戲組隊頻道及身份組的對應、分類覆寫和現有路由核對。切換「全部遊戲」可略過個人化排序，仍受原卡權限與查詢上限限制。無法核對時提示重試。
- 看板上的「先揪人，時間再夾」先私下選遊戲，核對已有意向及約局。沒有合適卡片時先顯示目的地，再由本人確認靜音發布。確認時重新核對權限、路由、當晚紀錄。不得代為報名或開啟通知。
- 海港圖用於私人看板，球場圖用於 FC 結束紀念票，酒吧圖用於新收藏達成里程碑。會員卡未指定風格時用翡翠金章，保留明確選擇。四張圖片各小於 100 KB。原歡迎卡維持窄橫幅及八個按鈕。

### 約局探索及隊友圖示驗收

- 私人主選單、功能搜尋及完成自助驗證後的私人回覆可直達「今晚有空」。開啟主選單不預先查詢原卡。按下後先私人回應，查閱目前至香港時間下一個 04:00 前仍有名額的約局。瀏覽不會登記有空、報名或通知玩家。公開 Welcome 的「今晚玩什麼？」沿用舊按鈕 ID，改開私人 Live Board，不再受 FC 試行期限限制。舊版 FC 私人確認仍受原期限限制。
- 只對候選約局查原卡和權限，等候後重讀狀態。跨過 04:00 時請重新整理。私人清單依次優先顯示目前頻道、本人近 30 個本地日期內至少兩天曾發起預約的常用頻道（沿用前三名）、新手友善約局，再列其餘約局。每組按時間排列。常用頻道只從本次有合資格結果的頻道選出，不推斷玩家到場或上線。一般瀏覽順序不變。
- 用 Python 3.11 執行 `PYTHONPATH=tests python -m unittest test_welcome_verification test_welcome_game_id test_plan_browse_shortcuts test_quick_bar_menu test_member_menu_search`。另用測試帳戶驗收手機版按鈕、原卡跳轉、雙方登記同意及撤回，不在正式頻道代為報名。

- 從私人「約一局」開啟「今晚玩什麼？」。只有內建的多人遊戲可提供圖片、連結及草稿名稱。沿用遊戲情報的 Steam 快取，按有日期的有效名次排序，無資料時顯示俱樂部選介。這不是本社群的遊玩人數。圖片來自 Steam，載入失敗仍可閱讀及操作。
- 「公海約局草稿」僅在有唯一可用的公海吹水頻道時提供。開表單及預覽不發布，檢查目的地後才可確認。測試時停在私人預覽。
- 私人名單只讀目前伺服器的頭像快取，沒有頭像時保留識別及狀態。每頁最多六人，翻頁重查原卡和權限。公開卡不列名單。測試使用合成帳戶。
- Python 3.11 跑 `python -m unittest discover -s tests -p 'test_plan*.py'`，覆蓋篩選、推薦、暫時失敗、跨頻道草稿、頭像及權限撤回。

### 公開 Game Tag 登記與私人會員卡

- 正式入口只在指定伺服器唯一同名文字頻道 `留game-tag（非聊天）🆔`，不掃描舊訊息。上線前核對頻道、訊息內容 intent、查看／讀取歷史／回覆及嵌入連結權限，並向會員說明原文和回覆公開、會存入本人會員卡，以及 PSN 和 Steam 會查詢官方公開頁。私人會員卡只在本人明確提交非空且符合格式的 Steam 數字或個人檔案網址時查詢 Steam。私人輸入玩家名稱只提供搜尋連結，開啟時才會將名稱帶到 Steam。查看、交換、刪除均不查詢。
- 每則一個 `PSN:Player_01`、`EA:Player_01`、`Steam:12345678`（也接受 SteamID64 或 Steam 個人檔案網址，見[各遊戲好友識別方式](game-id-platforms.md)）或 `Riot:Player#TW`。格式錯誤即時靜音提示。發出起 300 秒後以原訊息重新核對。無法核對或最後一次編輯已過截止時間則放棄，不接納遲來修改，需另發一則。Discord 仍可編輯原文。公開會員卡只附本次提交的 ID，不會連帶公開其他平台、替代帳號或餘額。可核對的官方連結只放在卡片內。公開檔案相符不證明帳戶所有權。
- 同 ID 不重發卡。同平台新 ID 先讓原作者選取代主帳號、新增或取消，於原文發出 15 分鐘後失效。每平台最多五個額外帳號，於私人「管理遊戲 ID」切換或移除。只有主帳號參與現有互加，變更主帳號撤銷舊同意。移除會員卡資料不會刪除已公開內容。
- SQLite 只留登記收據和變更時間約 15 分鐘，按原訊息編號處理。發送前提交，回覆失敗不重試寫入或重發，請到私人會員卡核對。佇列不保存訊息正文。停用可把 config 的入口名設為空字串後按正常程序發布。回退程式不刪除舊資料表或回滾會員修改。
- Steam 代稱核對失敗或填寫玩家名稱時，原作者可從靜音回覆進入私人搜尋。先核對來源與時限，再由玩家貼上網址或數字，核對成功後顯示固定個人檔案與代碼，只有本人確認才寫入。測試錯誤網域、同名、改名、來源被刪除、權限失效、重複提交與同時修改。詳見[搜尋流程](game-id-platforms.md#steam-玩家搜尋)。
- 隔離驗證用 `PYTHONPATH=tests python -m unittest test_game_tag test_game_ids`。測試區的體驗交流只接受明確前綴 `試填 PSN:Player_01` 或 `試填 Steam:Player_01` 等，立即預覽卡片或格式提示，會核對支援的公開頁，完全不寫入會員卡。這個入口不能驗證五分鐘後的正式寫入。勿輸入密碼或登入名稱。

### 訊息 Apps 與會員卡

- 手機長按訊息或桌面右鍵 → Apps →「查看會員卡」。僅操作者可見，無私訊或通知。與分享預覽及 Game Tag 登記卡共用頭像、風格、等級、等級稱號、已選展示稱號及完整年資。長按查閱、分享預覽及用 /levels rank 查他人時，可見酒吧收藏款數及下一個不同稱號，不顯示訊息內容、遊戲 ID、酒名、XP、進度、排名、角色同步狀態或餘額。公開 Game Tag 回覆不加收藏數或下一稱號。本人從選單、簽到或 /levels rank 看自己的詳細卡時保留私人資料。試填可讀公開卡面，不寫入會員資料。卡上的「我的會員卡」「登記 ID」只開操作者自己的私人頁。
- 「約一局」開啟目前頻道的私人約局流程，不會邀請原作者或自動報名。「請喝一杯或加油」先顯示對象及提示，只有本人在兩分鐘內按「公開請喝一杯」或「公開加油」才會提及對方。重新核對原訊息、操作者的發送權限及對方的查看權限。私人討論串須雙方仍在串內。沿用既有冷卻與派分。
- 離線驗證以 Python 3.11 執行 `PYTHONPATH=tests python -m unittest test_message_apps test_game_tag test_quick_bar_lifecycle test_quick_bar_flows`。上線後核對伺服器指令同步、兩帳戶分別查閱及公開卡保持不變。一般驗收停在私人確認頁。

### 我的俱樂部驗收

- 從公開選單按「我的俱樂部」或從驗證完成後的私人確認按「首局指南」。原訊息不變。看板按需核對最多五張今晚約局、三個現場招募及一張本頻道自己的招募原卡，分別顯示最多三項，完整約局另有入口。新手同行與同好配對沿用同一頻道的單一登記，確認才取代舊選擇，下個香港時間 04:00 到期。
- 用兩名已驗證測試會員在同一測試文字頻道建立、輸入小隊碼、刷新、退出。僅讓同隊仍可讀取的會員看到暱稱。小隊碼可轉交，限同頻道，最多十二人。小隊建立九十日後失效，沿用原有資料庫及每日清理。退出後短暫保留三十分鐘的版本記號防止舊表單重送。小隊不派角色，不代邀或代報名。重新開啟才會核對最新名單。
- 活動提案按香港時間計算下一次建議日期，先查同時段原卡。選擇草稿不發文，正式確認走原有發布流程。私人精華頁只選當月活躍公開攻略帖，從最近六個候選選最多三個可讀連結。試玩只連回原論壇，不轉載受限內容。
- 管理員在社群成效查看二十八日新加入樣本。首次到場及另一場回訪各有七日觀測期。只依連結分組，不能證明點擊來源。遊戲只用可辨認標記，FC 試行以外只把已知遊戲標籤放入原場次欄，未辨認或欠缺的歷史資料不回填。每週回顧的「一週再聚」只由上週可讀的不同日期、不同場次計算，不派角色、EXP 或幣。
- 復原可回退程式，舊版本忽略新增的小隊表。未經另行批准，不在正式環境建立隊伍、發送活動、調整權限或開放網頁索引作測試。

### 首局及救場試行

- 用合成帳戶測試自助驗證後的私人回覆及「我的俱樂部」。本次入群未滿 72 小時才突出「首局指南」。時間未知、未來或已滿 72 小時沿用原版。這按本次入群時間判斷，與只計首次加入的統計口徑不同。
- 「首局指南 → 今晚有空」只開配對面板。從遊戲組隊頻道按「先揪人，時間再夾」會先核對同區本晚約局及意向，有卡先看原卡，否則顯示私人預覽。只有本人確認後才可在原頻道靜音發布。發起人列為有興趣，不會自動報名。每晚以香港時間 04:00 為界，沿用原有發送收據及確認前查重。
- 在「名單／管理」或本頻道的「即時看板」查看發起人提示。只差一人，或建立已滿 15 分鐘而無報名紀錄時提供建議。看板只檢查本晚一張符合條件的自有卡，從這次已獲准查看的同區同遊戲同模式招募中，提示相差不超過 30 分鐘的場次。只在打開或刷新時更新，不會自動合併、邀人或私訊。
- 「管理工具 → 社群成效 → 新人到場／邀請來源」按來源列出 72 小時、七日首次及七日再到場。先查覆蓋及未到期人數。不能用不完整的窗口計算成功率，亦不能用到場代表完成遊戲。
- Python 3.11 執行 `python scripts/verify.py members`、`python scripts/verify.py plans`、`python scripts/verify.py growth`。線上驗收停在私人預覽。回復時可還原本輪程式，毋須還原資料庫或移除既有意向卡。

### 會員卡的社群認同

- 長按或右鍵點選其他會員的訊息 → Apps → 查看會員卡。完成驗證的玩家可以在私人卡面讚好或取消。操作時重新確認原訊息、讀取權及身分。卡面失效時從對方的訊息重新開啟。每對玩家各方向最多一份。
- 作品只計指定遊戲攻略庫及遊戲試玩區首帖上的普通 ❤️。同一人可以支持同一作者的不同作品。系統從啟用起依 Discord 事件記錄，不掃描舊反應。未能重播的離線事件可能令數字與 Discord 不同。
- 兩個數字獨立，會員卡只顯示讀取當刻的總數。分享後的圖片或既有公開卡面不會自動更新。沒有來源連結、讚好者名單、通知、排行榜或額外 EXP，與賜酒、每局隊友讚賞無關。
- 使用現有統計資料庫中的 player_likes 和 work_likes。離線驗收用 Python 3.11 執行 `python scripts/verify.py members` 及 `python scripts/verify.py growth`。回復舊版可保留新增資料表。
- 論壇快捷反應不隨啟動修改。在已授權的正式環境執行 `python -m scripts.forum_hearts`，核對清單後用 `--apply` 加上該次摘要，再執行一次唯讀核對。只改四個已核實的差異。若中斷，重新核對剩餘清單。還原時按腳本 BEFORE 逐一核對原值，只在目前仍為 ❤️ 且另獲授權時復原。

## 助手導覽驗收

執行 `python scripts/verify.py members`。歡迎卡與指南開啟私人導覽，私人主選單可原位切換。檢查未驗證提示、語言、舊按鈕、讀取權限及圖片不可用時的文字。單純查看不會報名或通知隊友。

部署只影響新歡迎卡及新開啟的選單。另行獲准更新公開指南後，管理員在原 bartender使用指南 頻道使用 `/社群入口`。先記錄原文及按鈕，確認同一則助手訊息更新、沒有新增訊息或提及。找不到指定指南或按鈕不符時停止，不另發。若需回退，須一併還原公開指南的原文及舊按鈕，單靠回退程式不會復原 Discord 訊息。
