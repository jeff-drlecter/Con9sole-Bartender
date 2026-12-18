# Con9sole 會員等級

## 會員等級與稱號

會員卡按累積 EXP 顯示達到的最高稱號。Discord 的等級角色只保留最高一級。「Verified」記錄會員的驗證狀態，與累積 EXP 分開處理。

| 等級 | 累積 EXP | 稱號 |
| ---: | ---: | --- |
| 1 | 1 | 俱樂部新朋友 |
| 5 | 355 | 俱樂部新秀 |
| 10 | 1,655 | 俱樂部熟客 |
| 15 | 3,955 | 俱樂部會員 |
| 30 | 16,855 | 俱樂部會員 |
| 50 | 48,055 | ★1｜俱樂部會員 |
| 100 | 196,055 | ★2｜俱樂部會員 |
| 150 | 444,055 | ★3｜俱樂部會員 |
| 200 | 792,055 | ★4｜俱樂部會員 |
| 250 | 1,240,055 | ★5｜俱樂部會員 |
| 300 | 1,788,055 | ★6｜俱樂部會員 |
| 350 | 2,436,055 | ★7｜俱樂部會員 |
| 400 | 3,184,055 | ★8｜俱樂部會員 |

新會員從 0 EXP 開始。在可計分的頻道發出第一則有效訊息即可取得 1 EXP，達到 Lv1「俱樂部新朋友」。其他既有 EXP 來源也計入門檻。Lv2 需要累積 55 EXP；Lv1–4 共用「俱樂部新朋友」稱號，Lv5 起顯示「俱樂部新秀」。

Lv50 起每 50 級增加一星，Lv400 起顯示八星。Lv30 保留原有角色 ID 和權限。Lv75 不再是獨立獎勵階梯：Lv50–99 統一使用 Lv50 的「★1｜俱樂部會員」。實際等級、EXP 門檻及每週與總排行榜不變。

會員達到 Lv10 時，升級日誌按伺服器設定顯示，並採用靜音方式。已有 Lv10 至 Lv14 的會員可按現有 EXP 同步「俱樂部熟客」，毋須重新賺取 EXP，亦不會補發歷史升級通知。

### 現有伺服器套用方式

1. 在 Discord「伺服器設定 → 身份組」將原有的「Lv 5 註冊會員」重新命名為「Lv 5 俱樂部新秀」，保留原角色 ID。
2. 建立「Lv 10 俱樂部熟客」專用角色，放在 Lv5 與 Lv15 之間。角色權限維持空白，各頻道亦不設角色權限例外。
3. 管理員執行 `/levels rewards_sync`，在 `club_rank` 選擇剛建立的角色。核對私人預覽的角色 ID 及受影響人數，再用相同角色、`commit:true` 和預覽回傳的 `preview_digest` 確認。下一次角色同步會按現有 EXP 處理；原有 Lv15 語音房人數管理門檻繼續適用。

### 已啟用 Lv10 的伺服器套用星章

保留既有等級角色 ID，在 Discord 原位改名。Lv15、Lv30 的角色名稱保留等級前綴。Lv75 已併入 Lv50，不再派發或重新建立 Lv75 獎勵。每 50 級的角色使用「★1｜俱樂部會員」至「★8｜俱樂部會員」。將新增的五星及七星角色放在相鄰星級之間，保持零權限及無頻道覆寫。

管理員在私人頻道使用 `/levels rewards_sync member_stars:true` 核對預覽，然後帶同相同選項、`commit:true` 及 `preview_digest` 確認。已持有原角色的會員直接看到新名稱。這次改名不補發歷史升級公告。

### Lv75 合併相容規則

現行派角、啟用核對、角色預覽／同步和演練均排除 Lv75；既有設定中保存的 Lv75 reward row 不會在啟動或其他階梯同步時被刪除，亦不要求該退役角色仍存在。`/levels reward` 不接受新增 Lv75 對應。Lv75 在「全部等級」模式仍可顯示普通升級訊息，使用通用模板且不因 Lv75 提及會員；在「獎勵階梯」模式不發 Lv75 公告。Lv30 仍是原有獎勵階梯。

歷史 Amari 匯入／baseline 保留原 Lv75 等級、門檻、角色下限及來源對應，不把舊 Lv75 證據改作 Lv50。已保存的舊模板保留作證據，現行公告不使用 Lv75 專用模板。重啟後可還原原本非 Lv75 角色的未完成演練；若舊演練牽涉 Lv75 的原角色、待還原或回滾角色，會停止並要求人工核對，不自動重新派發退役角色。

這是程式行為變更；不會自動刪除 Discord 身份組、改頻道覆寫、移除持有人角色或補發歷史公告。正式角色處理另按當輪授權及即時核對進行。

### 啟用 Lv1 入門角色

1. 建立「Lv 1 俱樂部新朋友」，放在 Lv5 角色下方。此角色只顯示稱號，角色權限留空，各頻道亦不設權限例外。
2. 管理員執行 `/levels rewards_sync`，在 `entry_rank` 選擇該角色。私人預覽會列出需要同步的人數，供管理員核對。再以同一角色、`commit:true` 及預覽的 `preview_digest` 確認。
3. 已累積 1–354 EXP 的現有會員會沿用原有分數同步入門角色。0 EXP 的會員在首次有效計分後取得稱號；達到 Lv5 的會員繼續使用原有對應角色。

## 歷史參考：Amari 實測設定

2026-11-06 香港時間 23:04–23:08，在「🔑admins-指令」使用唯讀查詢：
`settings`、`multiplier show`、`rewards show`、`announce custom`、`announce level show`。
逐頁讀取了 10 個自訂等級公告。沒有改動 Amari 設定。

| 設定 | 實際結果 |
| --- | --- |
| Prefix | `:?` |
| 角色模式 | Replace 開、Accumulate 關 |
| 加入角色 | 無 |
| 離開清分 | 開 |
| 公告頻道 | 家用夠の成員等級日誌🎖️ |
| 公告 mention | 開 |
| Weekly Points | 開；未查得自動結算排程，不等於已自動每週重設 |
| 全服倍率 | 1 |
| 身份組倍率 | Server Booster ×2 |
| 頻道倍率 | 無 |
| 排除角色／頻道 | 兩者皆無 |
| 文字冷卻 | 60 秒 |
| 語音 XP | 開 |
| 語音倍率 | 5 |
| 語音結算 | 5 分鐘 |
| 語音最低人數 | 2 |
| 通用公告 | 恭喜 {user.ping} 升級! 依家你係 等級{level} |

| 等級 | 獎勵 | 自訂公告原文 |
| --- | --- | --- |
| 5 | 註冊會員 | 👋 {user} 升至 Lv.{level}，成為【註冊會員】！正式開展你嘅會員旅程啦～ |
| 15 | 活躍會員 | ✨ {user} 達到 Lv.{level}，升為【活躍會員】！繼續保持好表現！ |
| 30 | 常駐會員 | 💬 {user} 升到 Lv.{level}，晉升【常駐會員】，你已成為群內熟悉的存在～ |
| 50 | 高級會員 | 📈 {user} 成功達成 Lv.{level}，晉身【高級會員】行列，邁向社群中層！ |
| 75 | 資深會員 | 🛡️ {user} 獲得 Lv.{level} 成就，晉升為【資深會員】！長期守候有目共睹！ |
| 100 | 核心會員 | 🎯 {user} 升至 Lv.{level}，正式踏入【核心會員】階層，歡迎加入主力陣線！ |
| 150 | 白金會員 | 💎 {user} 現已晉升 Lv.{level}，榮獲【白金會員】稱號！高活躍代表！ |
| 200 | 黑金會員 | 🔥 {user} 升至 Lv.{level}，解鎖尊貴角色【黑金會員】！實至名歸！ |
| 300 | 榮譽會員 | 🏅 {user} 成為 Lv.{level} 的《榮譽會員》！你嘅持續參與係社群中不可多得！ |
| 400 | 傳奇會員 | 🎉 {user} 達成 Lv.{level}！正式晉升為【傳奇會員】👑 無人能及，傳奇由你創！ |

**範圍限制：**上述為 Amari 公開查詢回傳的伺服器設定；未取得內部資料庫、全體 XP 匯出、升級公式、公告全部等級／只限獎勵的隱藏開關，亦未實測語音靜音／AFK 排除細則。不宣稱取得未公開欄位。個人等級卡外觀不是伺服器設定。

## Auditor 狀態（2026-11-06）

**NO-GO：未可正式取代 Amari。** 審核及未通過的驗收門檻見 [LEVEL_AUDIT.md](LEVEL_AUDIT.md)。`activate` 已有程式碼層封鎖，不能靠勾選兩個確認繞過；只匯入等級的 `commit:true` 同樣封鎖。

## 新版行為

沿用現有 Bartender／單一 Fly machine／持久卷，不需要 AI、第三方付費 API、額外主機或新資料庫服務。`/data/community_levels.sqlite3` 是獨立 SQLite 檔，透過共用資料目錄解析規則定位。DB 操作均在 worker thread；寫入交易串行化。

- 新部署預設 `off`，不讀取戰鬥內容、不計 XP、不派角色、不發公告。
- `/levels admin` 或管理工具「等級管理」提供「開始試行／暫停計分／重新整理」按鈕。只有管理伺服器／Administrator 可改設定，Helper 不會因此獲得改 XP 權限。
- `preview` 記錄獨立 XP；不修改 Amari、不派角色、不發升級公告。試行 XP 可在接管時保留。
- `active` 正式模式才派獎勵，但本版接管入口已鎖定。角色寫入串行，讀最新持久 XP 及真實 Discord 成員角色；暫停確認會等待正在執行的角色寫入結束。只在跨越獎勵階梯時公告，預設不 ping。公告持久水位防止延遲事件重發，失敗後在下一次核對重試；角色派發失敗不宣布已成為會員。
- 文字 1 XP／60 秒；Booster ×2。文字及互動**共用**冷卻，避免同時聊天及刷按鈕雙倍累積。
- 真人在已核實的遊戲攻略庫建立新帖，首篇訊息額外獲得一次 **50 EXP**，另加原有政策下適用的普通文字 EXP。額外獎勵固定為 50，不受 Booster 倍率或文字冷卻影響；回覆、編輯、Bot／Webhook、私人討論串、一般論壇及模板不計此獎勵。沿用原有伺服器、會員、頻道／分類／身份組排除與計分模式；不新增 Verified 條件。
- 攻略獎勵計入文字及總 EXP、發帖當週的排行榜，並沿用正常等級角色及升級公告政策；不增加每日任務的有效文字則數、不使用管理員手動調分。試行模式只記分，不派角色或發公告；暫停時不記分。
- 首次載入此功能會持久保存 `guide_bonus_started_at`；較早建立的帖子不補發。重新載入保留原界線，正常延遲抵達的新帖仍可處理。`on_message` 與 Discord 的新串 `on_thread_create` 共用處理，舊串加入不觸發補分；永久 `guide_receipts` 以伺服器及 thread ID 去重，與 `guide:{thread_id}` 事件及 EXP 同一交易寫入，不隨七日收據清理或會員離會／重入而重複獎勵。不掃描或補發歷史帖。
- 攻略庫只接受 `config.GAME_GUIDE_FORUM_IDS` 的 13 個已核實遊戲論壇（2026-12-12 唯讀清單），且須為真實 Forum 的公開 thread，訊息 ID 等於 thread ID、作者等於 owner。新攻略庫需要先由管理員核實 ID 再經程式審核加入，不能靠改頻道名稱取得獎勵；模板 ID 明確不在清單內。無法讀取新帖原文時不猜測加分，另一個正常抵達的入口仍可安全重試；沒有背景歷史回補。
- Bot 活動每日最多 60 次；Booster 每次 2 XP，所以上限是次數而非 XP。可用 `/levels rates` 調整。
- 成功送出飲品（給操作人計）、成功訂閱開局通知可計互動；查看名單、Menu、取消訂閱、失敗操作不計。
- 同一 topic／同一玩家的訂閱只認一個事件 ID，7 天內反覆取消再登記不重複加分。
- Adventure Frontier：僅信任管理員明確指定的 Bot ID + 討論串 ID；排除 webhook。識別普通攻擊、寵物攻擊、死亡、護符救命與擊殺的公開結果。
- 玩家卡須有單一 Discord mention，且卡內帳戶名等於該成員當前 username。由此建立 hashed-name → Discord ID 對應；寵物卡只可沿用已確認對應。改名／對應不明時跳過，不能猜。
- 戰鬥以原訊息 ID 去重；冷卻內不加分的訊息也會標記，不能稍後編輯重領。只處理新卡及建立 120 秒內的更新，不掃歷史補分。這是結果歸屬，不是直接接收第三方按鈕事件。
- 同房有至少兩位合資格玩家時，按一般語音規則計時。只有一位合資格玩家時，該玩家分享畫面期間也可計時。預設每滿 5 分鐘獲得 25 XP，分享者另按原有規則每連續分享滿 5 分鐘獲得 1 XP。只開鏡頭不適用。AFK 頻道、暫離、關閉接收語音、舞台聽眾及原有排除條件仍然生效。只關閉麥克風仍可計時。
- 只有失去資格的玩家才會中斷計時。分享期間隊友加入或離開，分享者仍符合資格就沿用原計時。單人停止分享後，未完成的時間不會帶到下一次分享。轉房、斷線或重新啟動後重新確認資格，不追補未觀測時間。單人分享不會增加房內人數、共同參與紀錄或隊友語音任務進度。
- 總 XP 分文字／互動／語音／匯入基準；`/levels rank` 或主頁「會員等級」查看。
- `/levels leaderboard weekly:true` 使用香港時間星期一 00:00 的 ISO 週，無需手動重設。舊週紀錄保留；調整／匯入不進每週榜。
- 離開伺服器保留 XP；不刪除舊 Amari 資料。
- 持久化 XP、每週彙總、冷卻、7 天事件 ID、hash 對應；不保存原始聊天／戰鬥內容或明文 username。管理調整原因保留作審計，不能填 token 等機密。

## 指令

| 指令 | 用途 |
| --- | --- |
| `/levels rank [member]` | 私人等級卡及來源明細 |
| `/levels leaderboard [weekly]` | 私人 Top 10 |
| `/levels admin` | 設定摘要及試行按鈕 |
| `/levels source bot channel [remove]` | Adventure Frontier 來源白名單，需選討論串 |
| `/levels inspect channel message_id` | 只讀診斷白名單戰鬥卡格式，不建立對應／不計 XP |
| `/levels rates` | 冷卻、每日互動次數、語音分鐘／XP |
| `/levels exclude [channel/role] [remove]` | 排除頻道／分類／forum／身份組，thread 繼承 parent 排除 |
| `/levels reward level role [remove]` | 明確設定獎勵角色，不猜角色名稱／ID |
| `/levels adjust member delta reason` | 管理調整並保存原因，不進週榜 |
| `/levels import_levels file [commit]` | 只准 CSV 預覽；等級寫入已被 auditor 封鎖 |
| `/levels activate ...` | 本版鎖定；未達無損搬遷及實測條件不能啟用 |

## 舊資料及上線步驟

**現時不可正式搬遷。** 只提供試行／預覽，不會自動將會員清零或拿走角色。

1. 可經審核部署 off／preview，Amari 仍是正式資料來源；不可同時讓兩個 Bot 派等級角色。
2. 指定真實 Bot + thread 白名單，讀取真實 gateway battle embeds，將去識別化樣本加入測試，完成實際玩家及寵物一次入帳驗收。
3. 完整匯出所有範圍內會員的 Discord ID、原始總 XP、等級、級內進度、週榜、獎勵角色；驗證人數、欄位語義及雜湊。當前帳戶 Developer Portal 顯示沒有 access，未取得此快照。
4. 歷史遷移使用 Amari 的 [XP Info](https://amaribot.com/xp-info) 參考表，Lv1 的舊門檻為 35 EXP。現行 Con9sole 的 Lv1 門檻為 1 EXP；Lv2 起沿用原公式 `20 × (L−1)² + 35`，Lv400 為 3,184,055 EXP。
5. 確立共同切換時間 T。試行是測試資料，不可把 T 時刻 Amari 全量快照直接加上 T 之前的試行文字／語音 XP；兩者已包含相同活動。需按來源及時間建立互斥遷移策略，測試不重複也不漏分。現有 ledger 沒有足夠逐筆金額來源供安全重建，因此舊等級寫入入口已封鎖。
6. 完成 ledger／設定／角色備份及還原演練，驗證停機、重啟、REST 403、資料庫失敗及切回 Amari 的 post-cutover XP 處理。
7. 核對全部 10 個角色、角色權限／排序、公告頻道權限及自訂公告；現時 generic milestone 公告尚未完整重現 Amari 的 10 個模板及其他公告模式。
8. Auditor 根據驗收證據批准後，才另行改程式解除接管封鎖；兩個布林確認不構成批准證據。

暫停只停止日後計分／角色操作，不等於還原已修改角色，也不會將新版 XP 同步回 Amari。不能將部署版本回滾當作資料／角色回滾。

## 驗證及限制

離線測試覆蓋並行去重、重啟冷卻、共用冷卻、活動上限、香港週界、來源隔離、Bot／webhook 排除、玩家／寵物歸屬、預覽不改角色、匯入去重及級別邊界；整個 repository suite 亦需通過。

尚未驗證：線上原始 Adventure Frontier Embed 是否完全符合 parser、全體 Amari 名單完整度、Fly 當前剩餘記憶體。公開頁面的文字可讀不等於 Discord gateway 已驗證。現有主機設定為 shared CPU ×1／256MB，有持久卷；低額外消耗是設計目標，不是實測帳單保證。

公告可靠性限制：成功送出後、寫入 notice 水位前若 process crash，Discord REST 與 SQLite 無法同一交易，仍有重發窗口。未宣稱 exactly-once。角色／公告的 HTTP 失敗目前在下一次合資格核對才重試，尚未有持久背景重試佇列。

## Follow-up compatibility update

The auditor-driven continuation supersedes prototype policy differences above where applicable:

- Defaults now follow the observed source: all-level announcements, ping on, ten original custom templates, leave-clears-XP on. `/levels announcements` edits templates/mode; `/levels leave_policy` can select retention.
- `/levels rank` includes personal total rank. `/levels leaderboard page:... period:YYYY-Www` supports pagination/history; `period:amari-legacy` preserves the imported source counter. `/levels winners` previews top3 and can publish in active mode; old counters are not deleted.
- Automatic persistent role/notice repair runs with backoff while ready/active. This supersedes the earlier next-interaction-only retry limitation. The crash-after-send-before-ack ambiguity still applies.
- Raw snapshot migration and recovery primitives now exist, with executable failure tests. They are offline-only and do not remove `REPLACEMENT_READY=False`. The level-only Discord import remains blocked.

Offline transfer commands (Bot must be stopped and feature off):

```bash
python scripts/level_transfer.py --db /data/community_levels.sqlite3 --guild GUILD_ID --offline backup --output /data/levels-before.sqlite3
python scripts/level_transfer.py --db /data/community_levels.sqlite3 --guild GUILD_ID --offline import-snapshot --snapshot /secure/amari.json --roster /secure/independent_ids.json --source-count SOURCE_COUNT --backup /data/levels-before-import.sqlite3
# Add --commit only after preview, authoritative source and cutoff evidence are reviewed.
python scripts/level_transfer.py --db /data/community_levels.sqlite3 --guild GUILD_ID --offline restore --backup /data/levels-before.sqlite3 --sha256 BACKUP_SHA --checkpoint /data/levels-before-restore.sqlite3
```

Snapshot schema1 requires `source:amari`, guild_id, UTC captured_at/cutover_at/source_frozen_at, explicit source weekly_period, and users containing user_id/total_xp/level/level_xp/weekly_xp. Source frozen_at must equal the common cutover timestamp. IDs/expected count are independently supplied; the snapshot cannot certify itself complete. The current tool imports XP/weekly counters only; settings/role snapshots must be separately reviewed and restored through a safe plan. A restored SQLite DB does not by itself restore Discord roles or write new XP back into Amari.

`/levels inspect ... raw_private:true` is a trusted-source-only Administrator diagnostic that returns the real embed schema privately. It does not credit XP or alter bindings. Default unsupported formats return structure-only metadata. Source allowlist and both channel/history read permissions are required before any content export. Review and sanitize captured fixtures before publishing them.

Live diagnostic UX correction: Discord's channel picker may omit old/unjoined threads. `/levels source_card message_link:...` derives the exact Bot+thread from an explicitly selected card, checks guild/user read permissions, and joins active threads without unarchiving old ones. `/levels inspect_link message_link:...` uses the same guarded lookup. Configured threads are joined when they become active; uncached edit events use a guarded fetch fallback. This avoids guessing a channel from picker defaults.
