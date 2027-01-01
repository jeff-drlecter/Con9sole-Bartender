# 私人查房授權與免按鍵演練（未啟用）

同一份 Draft 有兩條隔離演練。新路徑由機器獨立觀察，舊路徑保留 Admin 原本入口。兩者都無權切換映像或套用功能版本。舊發布流程維持原狀。

```sh
PYTHONPATH=tests python -B -m unittest test_voice_observation test_voice_observation_authority test_voice_observation_link test_voice_machine_observation
```

## 無人值守查房（Beta）

1. 受保護主程式先用真實運行版本、機器、生效版本、協議及健康狀態執行 `voice_machine_observation.preflight`，放喺認領鎖、發起部署及備份之前。唔讀候選版當現役。舊 v2 回傳 `supervised_first_install_required`。不明、未獲信任或錯版本回傳 `missing_or_unverified_receiver`。兩者都要停。`observe` 連線前再次做同一檢查。
2. 可信控制端預先固定 `workload-policy.json`，只含已安裝接收端完整 SHA（receiver）、受保護可重用工作流程完整 SHA（verifier）、GitHub 實際 subject（subject）。唔接受任務輸入或 PR 設定信任來源。控制端重新核對原鎖、授權範圍、CI、06、合併樹、成本、回退、先前兩份不同來源時點嘅獨立查房收據及狀態。每次讀回都要核對撤銷及有效性。
3. 只限將來獨立受保護嘅 `voice-attest.yml`，由原正常 main push 引用完整 SHA，核對工作只需 `id-token: write`，唔獲部署密鑰，唔執行候選程式。固定可信副本嘅 `voice_workload_request.cjs` 經 Actions core 同已認證私人通道讀一次挑戰，按原始位元組嘅 SHA-256 申領 [GitHub OIDC 身份](https://docs.github.com/en/actions/reference/security/oidc)，只喺原連線送返一次。唔寫檔、日誌、工作輸出或重試。無啟用 workflow 或改任何權限。
4. `voice_workload` 向 GitHub 固定公開 JWKS 端點讀驗簽公鑰，唔跟重新導向。用 Node 原生驗簽，核對 public repo、owner 數字 ID、主分支保護、事件、託管環境、工作流程、可重用版本、執行及次數、挑戰同有效期。控制端需受信任系統 Node（Linux `/usr/bin/node` 或 Mac `/opt/homebrew/bin/node`），欠缺即停。隔離測試用測試機現有 Node 自產短期合成材料，無真 GitHub 令牌或實際機器授權。
5. 專用簽署代理同現有防重紀錄沿用，機器觀察獨立用途。備份還原對帳後再由獨立來源核對全域空房。最後讀回須保持同一挑戰、範圍、收據及完整覆蓋，任何語音事件或失聯即撤銷。Bot 兩次取樣都要原 HTTP 及 Gateway 覆蓋，逐步重查修訂。磁碟盤點移至背景執行，保留每段 5 秒、開始最後取樣 10 秒、完成 15 秒、整輪 300 秒上限。局部空房同控制端結果都唔可以當發布許可。

### 首裝及回退

現役 v2 同發布器各自要求當輪私人確認。沿用 OPERATIONS 指定分階段程序，第一階段須原流程有人監督，唔可以由候選版為自己放行。接收端未獲核實前唔啟用新發布端。若完全唔接受首裝監督就保持暫停。正式啟用仍欠可信策略與固定工作流程、獨立查房及授權讀回、兩端受保護配置與私人連線、切換前撤銷驗收同獨立批准。實際服務及現有工作流程無接線。回退須先停用新呼叫端、保留帳本及代次，再按原規則核對舊版組合。唔可因新流程失敗自動降級重試。

## 原有 Admin 路徑嘅證據如何串連

1. `Observer.observe` 先獨立讀回指定 Admin 同預審、私查、持鎖及版本證據，驗證簽名，再以 SQLite 交易登記已用。每次跨步重驗，成功登記後即使取消、無回覆、程序退出都唔會退回名額。
2. 以現有 LiveVoice 核對 HTTP 語音房清單及 Gateway 狀態，涵蓋 AFK 及舞台。檢查現有約局與通知狀態，即使可恢復嘅活躍約局亦保守停止。合成資料經現有備份及 SQLite 還原檢查，再比對約局快照。
3. 模擬指定 Admin 喺指定頻道執行私人查房第一頁，核對私人回覆同禁止提及。每次備份同回覆各自用新嘅記憶體物件作配對。回覆收據只代表測試替身收到呼叫，唔證明真人睇過、同意或 Discord 已送達。
4. 第二次 LiveVoice 取樣前後重驗權限、狀態、版本及約局快照。語音修訂改變、重連、收據過期或資料不明即停止。每次取樣少於 5 秒，整輪少於 300 秒。由私人報告取樣起，少於 10 秒開始最後取樣，少於 15 秒完成，唔借用等候真人嘅 45 秒。
5. 結果只分 `EMPTY_OBSERVED`、`BUSY`、`UNKNOWN`。無授權位元，禁止當布林值使用。空房對照測試另外證明現役 v2 缺真人確認仍然拒絕。

## 可信來源同一次性紀錄

- `scripts/voice_observation_authority.py` 限一般受保護 main push。只接受由受信任控制端獨立讀回嘅資料。按共用鎖 status 格式核對 work、held、無待辦、當前與最近一次認領一致、操作者、工作號、PR 同候選。鎖本身唔代表批准。
- 以 OpenSSH 驗證 Ed25519 簽署，專用用途 `con9sole.private-voice.observation.v1`。簽署內容由 `_payload` 從讀回值重建，包括固定 repo、workflow、當輪批准編號及期限、鎖代次、PR/head/main、CI 及覆核回執、run.attempt、機器、映像與生效版本、指定 Admin 嘅一次性會話代號、約局摘要及儲存代次。有效期最多 300 秒。簽署方只可為已獨立批准嘅單一觀察簽發，禁止用部署權限、對話文字或自行提供嘅公鑰代替。
- `control(sock, operations)` 嘅 operations 只提供控制端獨立即時核實嘅 Evidence。唔可以由請求或簽署檔回填。當中嘅鎖快照一律丟棄，改由 `voice_observation_readback` 每步執行原位 `gate.py status`，只繼承原操作者身份。控制端唔認領、釋放或更新鎖。鎖空閒、操作者不符、交棒、等候覆核、逾時或無法判斷均停止。
- 同一控制機只可使用一份預先配置、持久、獨佔權限嘅防重資料庫，與發布鎖分開，無權派鎖。以 `BEGIN IMMEDIATE` 同唯一約束分別保護 run.attempt、認領編號同批准編號。未能提交即停，無自動重建或清理。只存三個編號及摘要。唔可跨機複製或還原舊庫後直接沿用，必須先撤舊授權並由可信控制端換代。未證明跨機、磁碟回捲或控制機失陷後仍可防重。

## 專案獨立配置

控制端固定用執行帳號主目錄下嘅 `Library/Application Support/Con9soleRelease/observer`，Bot 端用 `/run/con9sole-observer`。兩端各自由可信管理端預配，檔案與目錄限該帳號獨用，唔接受重導路徑或硬連結檔案。唔從 PR、環境變數或網絡請求載入信任來源。只可用已覆核、受保護嘅本機副本。首次由操作員單獨執行 `voice_observation_setup.initialize()` 建立空帳本及外部代次標記，唔會產生金鑰。目錄或標記已有、半途失敗、遺失帳本都唔准自動重設。`inventory()` 只檢查檔案是否存在及基本保護，唔等於身份有效。

| 位置 | 必需配置 |
| --- | --- |
| 控制端 | `signer.pub` 只含一條 Ed25519 公鑰，`signer.sock` 只接專用 OpenSSH agent，`generation` 為 32 個小寫十六進位字元，`use.sqlite3` 必須已有匹配代次同防重結構。 |
| 獨立批准 | `approver.pub` 由持有人經可信途徑配置，與 signer 分開。持有人獨立核對當前範圍後提供精確 `_payload` 位元組 `approval.json` 同專用用途 `con9sole.private-voice.approval.v1` 嘅 OpenSSH 簽名 `approval.sig`。批准私鑰唔放控制端。撤銷即移除當輪批准。 |
| 各自一套 | `local.crt`、受保護嘅 `local.key` 掛載及指定對端嘅 `peer.crt`。控制端及 Bot 必須分開身份，Bot 憑證 DNS 名為 `bot.con9sole.invalid`。此名只作驗證，程式唔查 DNS。 |

1. `voice_observation_link.control` 同 `receive` 只接收已連接嘅私人串流。每輪建新 TLS 1.3 雙向認證連線，限定協議、雙方憑證指紋及單次隨機挑戰。無監聽埠、網絡尋址、明文後備或會話重用。驗收用本機 Unix socket pair，唔會接入 v2 socket。
2. 控制端嘅獨立批准來源須喺簽署前固定 `Approval`（編號、有效期、已批准嘅規範內容 SHA-256），讀回時另配當前 `Evidence`。控制端按 `_payload` 重建內容，包括專用簽署公鑰及兩端憑證指紋。摘要不符即停。只由專用 agent 簽署，驗簽及提交防重紀錄後先送出最少觀察欄位。簽署私鑰、簽名、會員 ID、共用鎖原文全不傳輸。憑證或公鑰換代須先撤回舊批准，保留舊帳本並重新核准。
3. Bot 信任已認證嘅控制端作驗簽方，另按本地會話核對 Admin、機器、映像及生效版。逐步核對次序、授權、憑證及語音修訂。末次通訊後再讀持久狀態，包含通訊時間核對 5／10／15 秒。只有控制端收到配對結果並重驗後先完成觀察，Bot 端局部結果無效力。斷線、超時或撤銷均停止。

## 首裝前嘅身份登記

只由操作員用已核准固定版本嘅受保護副本執行 `scripts.voice_observation_enrollment`。全程唔喺 PR runner、Bot 啟動、部署 workflow 自行建立身份。唔傳私鑰入對話、Git、工件、環境變數或命令參數。控制端同 Bot 端要有各自受保護嘅持久儲存，私鑰檔限當地執行者使用。程式不提供磁碟加密。Bot 端要由可信管理程序提供 UID 10001 專用掛載，唔用會員資料卷，唔假定映像含有管理工具。

1. 持有人喺獨立可信裝置建立專用 Ed25519 批准匙，妥善加密保管。只帶出 OpenSSH 公鑰頭兩欄，另經獨立可信途徑核對 `ssh-keygen -E sha256 -lf approver.pub` 嘅指紋。控制端以 `enroll_approver(public_key, expected_fingerprint)` 登記。私鑰絕不可放入控制端、Bot 或查房代理。登記並唔授權任何一輪查房。
2. 各端分別執行 `provision_tls(False)`（控制端）或 `provision_tls(True)`（Bot 端）。只喺當地建立該端一套 P-256 憑證，90 日有效。兩端互換公開 `local.crt`，由獨立途徑覆核對端 DER SHA-256，再各自用 `enroll_peer(server, pem, expected_sha256)` 登記。管理工具用 OpenSSL 3 驗用途、名稱、簽名及時效。Apple Silicon 用現有 Homebrew OpenSSL 3 驗公開憑證。檔案已存在、狀態不全或工具缺失都停止。到期前安排雙方重新核對，先撤舊批准，唔自動覆蓋、重簽或重設帳本。
3. 控制端喺獨立程序以 `with signing_session():` 啟動本輪專用 agent，唔借個人 agent。OpenSSH 喺私有臨時目錄產生當輪身份，載入代理即刪除暫存私鑰，最多載入 300 秒。喺同一段期間內先由持有人獨立核准包括該次公鑰嘅完整範圍，之後先可做觀察。退出即終止本輪代理，下一輪唔可以重用同一批准。程序硬中止後如有殘留，須先由持有人核實撤銷及清理，禁止搶用原 socket。
4. 首裝前再核對現役版全部人工及自動守門、唯一鎖、同版 CI 及覆核、備份還原、容量與成本。原版未通過絕不可用候選自證。新接收端、正式證據來源或正式授權未到位時，維持停用。上線與啟用須分開驗收。撤回保留帳本、舊工作流與人手確認。

## 正式界線

驗收用臨時代理、測試公鑰、兩張短效測試憑證、合成批准及隔離 status 程序。呢個版本無正式批核簽發、平台證據收集器、部署入口或自動安裝。未驗正式對端、有效持鎖時嘅正式授權、真人送達、跨機回捲及最後樣本後嘅變化。正式接線須先獨立驗收可信讀回、身份保管及通道，核對 Gateway 無阻塞，保留原有批准、CI、私人核對、備份、健康及回退。首裝依舊版流程，候選無權批准自己。未改 workflow、Bot 啟動或 v2 配對。停用時撤銷批准及專用身份，封存帳本與代次標記，唔好還原舊帳本。
