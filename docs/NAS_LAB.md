# C9-32 手動離線驗證

用合成資料重播 SQLite 程序中斷、查房及四組效能樣本。全程不啟動 Bot，不連 Discord、Fly 或 NAS 管理介面，不讀正式資料、會員或憑證，不發通知。結果只適用於本次樣本，不能作為發布、真機斷電復原或遷移驗收。正式映像排除工具、測試和本頁，沒有自動執行入口。

## 先核對環境

開發機只跑以下小型回歸。它會開短命合成子程序及臨時檔案，並用記憶體測試配對，毋須 Docker。

```sh
python -B -m unittest discover -s tests -p test_nas_lab.py -v
```

完整模式只在另獲准、閒置、沒有正式工作負載的 Linux 沙盤手動執行。只用已存在、已核實的離線測試底圖，需包含 Python 3.11 或 3.13、同一提交的雜湊鎖定相依套件及 shell。底圖不得含 Bot、資料、秘密、預設掛載、外連或健康檢查。先核實有足夠空間，離線 builder 不會拉取鏡像。若欠缺這些條件、需付費、共用卷或更改主機設定就停止。不要拿正式 Bot 映像或正式環境試跑。

以下例子使用 POSIX shell，先將 `LAB_BASE` 設為已核實的本地測試底圖完整識別，確認 Docker 指向指定離線沙盤。從乾淨的已審核提交取白名單檔案，保留提交、底圖及最終 image ID。實驗 Dockerfile 只為此封存包而設，不能用整個工作樹作為 build context。

```sh
set -eu
: "${LAB_BASE:?need reviewed local test base}"
docker image inspect "$LAB_BASE" --format '{{.Id}}'
revision=$(git rev-parse HEAD)
image=$(git archive "$revision" requirements.txt scripts/nas_lab \
    core/__init__.py core/gateway_reader.py core/live_voice.py core/voice_probe_ipc.py \
    core/json_storage.py tests/test_gateway_reader.py tests/test_live_voice.py |
    docker build --pull=false --network=none -q -f scripts/nas_lab/Dockerfile \
    --build-arg LAB_BASE="$LAB_BASE" --build-arg LAB_SHA="$revision" -)
printf '%s %s\n' "$revision" "$image"
for mode in recovery voice benchmark; do
    docker run --rm --pull=never --network=none --read-only --restart=no \
        --user=10001:10001 --cap-drop=ALL --security-opt=no-new-privileges \
        --cpu-shares=16 --memory=160m --memory-swap=160m --pids-limit=8 \
        --mount type=volume,dst=/synthetic "$image" "$mode"
done
```

每個模式單獨一個新匿名本機卷，不能指定來源、bind mount、其他卷或 Docker socket。工具只接受 `/synthetic` 上單一空白、私有、符合 Docker 匿名卷路徑的本機 btrfs、ext4 或 xfs 掛載。路徑外觀不能證明獨佔，操作者須先確認新卷及獨立環境。它持有獨佔鎖，只清理本次產生的隨機臨時目錄，成功輸出須有退出碼 0、完整結果及 `empty=true`。容器退出時 `--rm` 連同本次匿名卷一併移除。異常中斷若有殘留，先對照此輪容器 ID、映像、掛載目的地及精確卷 ID，核實非共用且沒有其他使用者才可按授權移除該輪孤立物件。身分不明就停，不按前綴或批量清除。程式回退只要停止使用此測試映像，不須回寫任何正式狀態。

保留 160 MiB 記憶體限制、每程序 CPU 32 秒、最多 8 程序、每檔 4 MiB、總時限 245 秒。最少可用記憶體 256 MiB 且達全機 15%，卷剩餘須超過 1 GiB，一分鐘負載低於 CPU 數 × 0.85。跑分前每 5 秒查一次，連續三次低於 × 0.55 才開始，跑分限 180 秒，每 10 次再查壓力。任何錯誤、壓力、逾時或結果不全均停止，不能將部分結果當完成。

## 如何判讀

- `recovery` 用 v1 合成結構提交 100 筆並備份，v2 提交第 101 筆後，僅讓持有未提交第 102 筆的子程序立即退出。重開驗完整性、結構、逐筆 EXP 和唯一回執。只有預期的健康失敗代碼及完整標記才自動回到 v1 一次，使用已提交的 101 筆重試，不用舊快照覆蓋。另複製六種新交易 WAL 前綴，預期復原筆數為 101、101、101、101、101、102，重試各得 102。計時包括程序啟動及檢查，未覆蓋硬碟斷電或主機重啟。
- `voice` 重用同一提交的 Gateway、即時查房離線測試及 Unix socket 私有配對。只用新目錄下的本地 socket，驗空房、有人、重播、期間進出及第二次有人。未驗真實 Gateway 或 API 時延，不取代任何人工查房及發布檢查。
- `benchmark` 固定四項各預熱 5 次，再各做 3 輪 × 100 次。報名為 10 局容量檢查及原子 JSON 寫入的簡化模型，排行榜用 10,000 筆合成事件取前十，圖像用標準庫產生 960 × 360 RGB PNG，SQLite 在 WAL、FULL 下每筆獨立提交 256 字元。沒有呼叫正式報名或出圖流程，亦不能直接對比早期 Pillow 跑分。每輪報中位數、最近秩 p95（毫秒）、程序 CPU 毫秒及佔量測時間比例、程序至該刻峰值 RSS（KiB）、錯誤數和輸出摘要。錯誤即中止，無完整成績。跨主機僅在同一映像、版本、資料、資源限制及相同輸出摘要下比較，另記 CPU、儲存媒體及背景負載。Discord/API 網絡延遲及未實測的主機一律列未驗，不能推算勝負。
