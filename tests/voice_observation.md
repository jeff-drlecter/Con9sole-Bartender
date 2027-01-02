# 私人查房授權與免按鍵演練（未啟用）

本候選只採用 GitHub 直連作為新查房路徑。舊 TCP 實驗只作回歸，無故障回退權。兩者均無權切換映像或套用功能版本。現役 Admin 入口繼續生效。

## 同一份候選及驗收界線

- 以本 PR 最終提交為準。已包含原截止時間修正，不再套用或另發一次。PR CI 只證明該候選。現行主線 push 仍會觸發正式流程，禁止靠合併測試。未登記只回傳 `ci-only` 的分流方案保留於 `tests/fixtures/unenrolled-release.yml.txt`，未接入 Actions。首裝仍需現役 Bot 人手確認，等待畫面亦由現役版提供。新按鈕只在換版成功後生效。詳見 [發布手冊](../docs/OPERATIONS.md)。
- 直連入口先查現役接收端，再由受保護宿主讀獨立機器政策簽署嘅觀察批准。安裝邊界嘅 `machine-approver.pub` 必須由獨立管理方固定、控制程序不可改寫，必須與觀察簽署身份不同。控制目錄只收 `machine-approval.json` 和 `machine-approval.sig`，唔接受工作輸入、公鑰自報或私人 Admin 收據。未提供簽發、安裝、密鑰或自動建立帳本功能。
- 驗證固定用途、時限、唯一批准及鎖代次、兩次觀察、執行輪次、已審候選及整段未上線提交。用公開 GitHub API 比對已合併 PR、CI 工作身份及確切執行次數、首父提交和受保護 main。最多八個未上線提交，資料不足、超時、限流、不同版本或舊簽署一律停止。CI 關聯清單為空仍須獨立核對已合併 PR，若有衝突則拒絕。
- 每次讀回核實簽署材料未變，最後觀察回執前再核 GitHub、現役狀態及原鎖。觀察結果唔會轉成部署批准。生產用獨立政策簽發端、唯一發布鎖及外部見證、GitHub 至 Fly 受限執行、正式發布端讀回及無人首裝都未啟用。未達成前保留原守門及操作程序，勿合併。

```sh
PYTHONPATH=tests python -B -m unittest test_voice_observation test_voice_observation_authority test_voice_observation_link test_voice_machine_observation test_voice_fence
```

## GitHub 直連 Fly（Beta，未啟用）

新工作只認固定機器及公開憑證摘要，由 `direct_registration` 產生待覆核設定。舊 TCP 設定不適用，失敗亦不轉用 Mac。工作透過 [Fly Machines API](https://docs.fly.io/api/machines/openapi.json) 將 TLS 1.3 加密資料經標準輸入送到固定指令。只容許四次順序交換，分別作兩段握手、一次 OIDC 驗證及備份後存活核對。禁用重新導向同重試。HTTP 200 仍須有明確成功退出狀態、正確次序同加密回執。斷線、分段不完整、錯序或超時即停。無公開監聽埠。

- `voice_direct.observe` 由受保護宿主核實現役映像及原有證據，先過預檢再用唯一授權來源認領。每輪只接受同機受限 Unix socket。GitHub 唔可以控制鎖、版本、命令、查房結果或切換。正式部署端繼續用原有 production 保護，查房工作唔可以借用部署密鑰。
- `voice_fence` 需要預先核准嘅專案唯一台帳同獨立持久記錄。遷移前須停止舊鎖接受新認領、核清在途工作及全部舊收據、確認舊端不能再發鎖。禁止兩套同時生效。每次轉移核對儲存代次、順序、完整歷史摘要，以原值相符才可更新。認領、批准、執行次數同範圍均不可重用。發送結果不明時保留鎖，只有獨立核實終態先可交棒。過期或程序退出不會自動解鎖。回退須先停用新入口，對帳後保留最新防重紀錄。
- 防重驗收有真 SQLite 跨程序競爭。外部見證、授權來源、Fly API、GitHub 簽發及現役盤點均用替身。模擬本地台帳回捲時獨立記錄仍保留，兩份同時回捲不在保證範圍。正式啟用前要驗證獨立見證可用、跨機持久性、Linux 控制端隔離及簽署工具、獨立查房來源、實際延遲及費用。未登記摘要，未掛載專用限指令憑證，未遷移正式鎖。無新 Machine 或正式工作呼叫。

### 首裝決策

先用已安裝接收端核對，狀態不明即停止。現役 v2 只接受同一位 Admin 即時確認，OIDC 只能證明執行工作身份。依 [原發布手冊](../docs/OPERATIONS.md#private-final-observation-beta--mandatory-for-ordinary-cutovers)，無人首裝在現有規則下不可行。保持暫停。只有現役端已獨立支援並核准機器核對，先可以測試無人接入。查房成功仍無切換權。

## 先前私人 TCP 驗收（只保留隔離對照）

用 `scripts.voice_private_transport` 接收已由受保護宿主開好、專供單次連線嘅非阻塞 TCP 監聽 socket。模組唔會自行監聽、開防火牆、轉發埠、建立 VPN、接觸部署密鑰或執行發布。每次只接受一條指定來源連線，隨即關閉監聽。逾時、來源不符或未知即終止，唔改用其他地址。

- 控制端 `controller` 先由可信運行盤點核對接收端、實際映像及機器。舊 v2 會喺接受連線之前停止。控制端同 Bot 嘅受保護身份目錄各自保管 `private-route.json`，由各端獨立核實。共同欄位為 `machine`、`source`（控制端私網 IPv6）、`receiver`（單一指定機器 IPv6）及 `port`（該接收端既有非特權埠）。地址只接受規範格式嘅 fdaa::/16。唔用 DNS、共用負載平衡地址或任務輸入作路由。機器識別、版本、mTLS、權限及原有核對仍須全部匹配。
- 只有控制端另加 `ingress` 同 `runner`，分別係原有工作身份通道嘅接收同來源私網 IPv4。前者要同已核實公開設定嘅 443 端點一致，後者要由私網管理方獨立固定。Bot `receiver` 只接受指定來源同本機指定埠。正常運作要先證明兩段私網、授權、隔離同零額外費用。單靠 [GitHub OIDC](https://docs.github.com/en/actions/how-tos/manage-runners/github-hosted-runners/connect-to-a-private-network/connect-with-oidc) 無法提供私網連線。[Fly 私網](https://docs.fly.io/networking/private-networking) 亦唔表示外部控制端已獲授權進入。
- 備份後至最終讀回期間，GitHub 工作要喺同一 TLS 連線答返新挑戰，再驗獨立查房同原有狀態。沿用原來期限，冇延長、冇第二次申領身份、冇切換權。更換呢個訊息格式後，兩端要使用同一已審核協議同重新固定工作 SHA。回退時先停用呼叫端及撤銷路由，保留使用紀錄。
- 驗收以 127.0.0.1 同 ::1 臨時埠替代私網地址，走實際 TCP、TLS、工作腳本及合成身份。另驗正式地址規則、撤銷、斷線同 v2 阻擋。未註冊正式地址，未驗 GitHub 至 Mac、Mac 至 Fly 實際網絡、正式身份或切換。呢個工具只做觀察。

## 無人值守查房（Beta）

1. 受保護主程式先用真實運行版本、機器、生效版本、協議及健康狀態執行 `voice_machine_observation.preflight`，放喺認領鎖、發起部署及備份之前。唔讀候選版當現役。舊 v2 回傳 `supervised_first_install_required`。不明、未獲信任或錯版本回傳 `missing_or_unverified_receiver`。兩者都要停。`observe` 連線前再次做同一檢查。
2. 可信控制端預先固定 `workload-policy.json`，只含已安裝接收端完整 SHA（receiver）、受保護可重用工作流程完整 SHA（verifier）、GitHub 實際 subject（subject）。唔接受任務輸入或 PR 設定信任來源。控制端重新核對原鎖、授權範圍、CI、06、合併樹、成本、回退、先前兩份不同來源時點嘅獨立查房收據及狀態。每次讀回都要核對撤銷及有效性。
3. `voice-attest.yml` 只接受 `workflow_call`。由正常 main push 引用完整 SHA，核對工作只需 `id-token: write`，唔獲部署密鑰，唔執行候選程式。固定 SHA 嘅 Actions toolkit 經已認證私人連線收一次 32 bytes 挑戰摘要，按該摘要申領 [GitHub OIDC 身份](https://docs.github.com/en/actions/reference/security/oidc)，只喺原連線送返一次。原先 `voice_workload_request.cjs` 係本機參考介面。正式工作將程式固定喺可重用版本入面，唔 checkout 候選分支，唔將令牌寫檔、記錄或輸出。
4. `voice_workload` 向 GitHub 固定公開 JWKS 端點讀公鑰，唔跟重新導向。用系統 OpenSSL 匯入公鑰並驗 RS256，訊息及簽章只經管道輸入。核對 public repo、owner 數字 ID、主分支保護、事件、託管環境、工作流程、可重用版本、執行及次數、挑戰同有效期。控制端毋須 Node。隔離測試仍用 Node 執行工作程式及簽發合成身份。
5. 專用簽署代理同現有防重紀錄沿用，機器觀察獨立用途。備份還原對帳後再由獨立來源核對全域空房。最後讀回須保持同一挑戰、範圍、收據及完整覆蓋，任何語音事件或失聯即撤銷。Bot 兩次取樣都要原 HTTP 及 Gateway 覆蓋，逐步重查修訂。磁碟盤點移至背景執行，保留每段 5 秒、開始最後取樣 10 秒、完成 15 秒、整輪 300 秒上限。局部空房同控制端結果都唔可以當發布許可。

### 工作身份同舊 TCP 對照

- GitHub 工作及控制端用獨立 TLS 1.3 身份。已有私人路由及獨立授權先可登記。控制端 `provision_tls(False, workload=True)` 專用工作憑證同 Bot 雙向認證嗰兩套分開。`voice_workload_link.registration` 只接受核實嘅私網 IPv4，回傳公開設定同摘要。唔可以將私人金鑰放入 GitHub。需要既有私人連線送到 `observe_job`，無 listener、開放埠、新服務或自動網絡配置。
- `C9_OBSERVER_PUBLIC_PROFILE` 只放已核實嘅公開設定。獨立核對摘要後以 `enrolled_workflow` 準備固定摘要嘅版本供覆核。未登記嘅模板、改過設定、錯 TLS 身份或舊版接收端一律停止。僅憑修改 repo 變數無法重定向工作身份。已登記版再按精確 SHA 固定到受保護呼叫端同獨立控制端。未登記或未接入前，呢份 Draft 唔會自行啟動，無權改 production 或 emergency-voice。
- 既有機器及角色保護先行，保留獨立查房及發布鎖。`observe_job` 收已連接嘅私人 socket，申領前同最後回覆前各查一次 [GitHub 公開執行紀錄](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run)，只接受指定 workflow ID、唯一固定版本、同一次仍在執行嘅正式 push。取消、失聯、限流、換版或超時都停。最後確認只代表核對完成，禁止用 GitHub job 成功狀態或事後重播代替切換當刻嘅即時撤銷檢查。
- 真實連線需要獨立核實 GitHub 託管 runner 至控制端嘅現有私人路徑、接收端、發布鎖、即時授權及查房來源。未證實呢條路徑存在。唔可將私人地址當成已連通。現有 Fly workflow 唔呼叫此工作，亦無新增任何正式權限。隔離驗收只代入合成簽發者、測試憑證及 socket pair。

### 首裝及回退

首裝只用本人獲准帳戶、指定伺服器同 Admin 頻道，核實管理員資格及全語音房同舞台可見性。查房者本人要對應當輪 run.attempt 同鎖定版本，喺原時限內自行確認。唔代按、共用帳戶、加權限或用機器收據冒充。未確認有合資格操作員就維持暫停。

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

Linux 直連控制端用 `/var/lib/con9sole-observer/controller`。舊 Mac 控制端用執行帳號主目錄下嘅 `Library/Application Support/Con9soleRelease/observer`，Bot 端用 `/run/con9sole-observer`。兩端各自由可信管理端預配，檔案與目錄限該帳號獨用，唔接受重導路徑或硬連結檔案。唔從 PR、環境變數或網絡請求載入信任來源。只可用已覆核、受保護嘅本機副本。首次由操作員單獨執行 `voice_observation_setup.initialize()` 建立空帳本及外部代次標記，唔會產生金鑰。目錄或標記已有、半途失敗、遺失帳本都唔准自動重設。`inventory()` 只檢查檔案是否存在及基本保護，唔等於身份有效。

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

驗收用臨時代理、測試公鑰、兩張短效測試憑證、合成批准及隔離 status 程序。呢個版本無正式批核簽發、平台證據收集器、部署入口或自動安裝。未驗正式對端、有效持鎖時嘅正式授權、真人送達、跨機回捲及最後樣本後嘅變化。正式接線須先獨立驗收可信讀回、身份保管及通道，核對 Gateway 無阻塞，保留原有批准、CI、私人核對、備份、健康及回退。首裝依舊版流程，候選無權批准自己。正式部署 workflow 沿用原版，Bot 啟動時只會喺已獨立登記後開啟私有對照接收端。現役 v2 本人確認繼續生效。停用時撤銷批准及專用身份，封存帳本與代次標記，唔好還原舊帳本。
