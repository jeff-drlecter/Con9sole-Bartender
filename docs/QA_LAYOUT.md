# QA 集中式開房及批量編排

只限 Con9sole QA (Beta)。管理工具離線執行，唔會登入、連接 Discord 或寫入伺服器，亦冇加入 Bot 啟動流程。只用合成資料或已授權嘅 QA 結構資料，唔好匯入訊息、會員名單、金鑰或正式服設定。所有輸入、輸出檔案留喺本機，勿提交入 Git。

## 桌面演練

在專案根目錄用 Python 3.11 執行。打開輸出嘅 HTML，調動遊戲次序、切換會員角色同分類，撳「模擬套用」後試「回復上一步」。用「匯出排序 JSON」儲存為 order.json。示範頁用 11 組固定 ID，名稱、起始次序、角色及版本例子唔代表即時盤點。頁面示範四區，匯出只含已配對嘅聊天入口排序。

```sh
python -m scripts.qa_batch desk > preview.html
python -m scripts.qa_batch sample > before.json
python -m scripts.qa_batch preview --snapshot before.json --spec order.json
```

核對輸出中所有差異。將 approval 值填入以下命令代替 APPROVAL。呢個值只用嚟偵測預覽後嘅改動，唔代表身份或發布授權。每次用不同輸出檔名，保留原始檔。

```sh
python -m scripts.qa_batch simulate --snapshot before.json --spec order.json --approve APPROVAL > after.json
python -m scripts.qa_batch restore --snapshot after.json --original before.json --spec order.json --approve APPROVAL > restored.json
```

模擬會重新計算差異，套用到副本，再核對重跑零差異。回復前會比對整份結果，若有其他人改動就停止。呢個回復只對本機副本有效。

## 自訂輸入

- 快照用 guild_id、channels，選做權限時另帶 roles，選做入會自選時加 onboarding。採用 Discord 物件格式，ID、allow、deny、permissions 皆為十進制字串。頻道需有 guild_id、id、type、name、parent_id、position，連同分類一併提供。權限需有 permission_overwrites。角色要有 managed。自選用 guild_id、prompts、options、role_ids。
- 規格用 guild_id 及 order，後者係要排序嘅聊天頻道 ID 清單。只交換同一分類、同類型目標佔用嘅位置，保留未列出嘅頻道。names 可指定目標文字頻道 ID 對新名稱。parents 只容許已知聊天及固定開房入口移返原定分類，唔同步權限。唔郁進行中、示範房或固定語音名稱。
- 可加 games 清單。每個遊戲填 chat、role（系列）、可選 updates、versions。每代填 role（版本），另可填 guide、hub、option。只有現役版本配原有固定 hub，舊版唔借用新版語音。共用聊天及更新跟系列，攻略同固定語音跟版本。新版本自選沿用系列角色。若要增加新固定語音入口，須另審 QA ID 表及路由。
- 權限變更要明確填 permissions 為 true，並核對遊戲同版本對照。只計算已配對嘅欄位，自選保留其他一般身份，頻道保留會員例外。未提供嘅遊戲或欄位唔會自動推斷。請先確認完整對照，包括原有例外，計算結果唔等同會員實際權限。
- 完整合成輸入範例見 tests/test_qa_batch.py、tests/test_qa_game_access.py。測試用開放或錯配嘅來源驗證阻擋、重排、清理已知舊授權及回復。未核實嘅真實對照唔應用作寫入。

## QA 私人入口

喺有權使用嘅遊戲聊天組隊頻道用 /menu → 開房。用固定聊天 ID 找語音入口，核實所在分類、版本身份、目前權限同現有小隊。使用 /開房 相同流程，唔會自動移動會員或公開出卡。新選單有效五分鐘，重新連線後須重新開選單。TFT 舊示範獨立標示「接棒示範」。新按鈕唔會接手示範房。正式服 TempVC 維持原樣。

候選留 Draft。將來若獲批准，先喺 QA 以普通會員驗證有權開房、冇版本權限、同時按兩次、撤權、空房回收及無公開訊息。未獲批准前唔部署、唔啟用其他客戶端、唔放寬 Bartender 權限。
