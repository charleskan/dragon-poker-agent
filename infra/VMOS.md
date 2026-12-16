# VMOSCloud 接入準備

2026-12-16 香港時間。基準為 [東京部署 49515310705](https://github.com/charleskan/dragon-poker-agent/actions/runs/49515310705) 的 `c744e5e`。GitHub 的 apply 成功，當時 Web 首頁回傳 200，未認證的 /healthz 回傳 404。本機 gcloud 授權已失效，仍要核對實際服務流量、Worker 映像及執行身分。[PR #3](https://github.com/charleskan/dragon-poker-agent/pull/3) 的 Play 與引繼變更仍在草稿分支。

目前有唯讀預檢及一次性的本機 Docker 測試流程。既有 Cloud Run 工作不會調用 VMOSCloud。沒有變更 Terraform、正式資料表、工作排程或正式供應商選單。

## 在專案根目錄檢查

使用安裝了 requirements-cloud.txt 的 Python 3.12。FRAME 是一張沒有個人資料、未裁切的原始遊戲畫面。Rabbit Hole 來源 `da67ad56b1be` 內的 vmos-proof-20261216/daily-title.jpg 可用於重現。

```sh
python -m scripts.vmos_preflight --frame "$FRAME"
python -m scripts.vmos_preflight --frame "$FRAME" --live \
  --key-file "$HOME/.config/dragon-poker-agent/vmos.env" \
  --backup Drapo-V08-Master-20261216-NoNotify
python -m unittest scripts.test_vmos_preflight
```

預設只檢查圖片尺寸。--live 另讀取同名備份、可複製的備份 ID、香港 Android 13 V08 日租 SKU 及錢包。採用帳戶的新購單價 goodPrice，金額為美元美分。本機檔案只可由持有人讀寫，每行為 VMOS_ACCESS_KEY 或 VMOS_SECRET_KEY 的 KEY=value。亦可省略 --key-file 使用同名環境變數。請勿把金鑰和登入手機的備份放進 Git 或容器映像。實機測試時只讀掛載本機金鑰檔。

| 退出碼 | 解讀 |
| --- | --- |
| 0 | 所選檢查通過。尚未驗證租戶授權、實時操控及引繼。 |
| 1 | 輸入、金鑰、API 或備份核對失敗。 |
| 2 | 尺寸不相容、缺貨、餘額不足，或命令列參數無效。 |

第一次線上查詢確認唯一指定備份可見，日租 100 美分，餘額 8 美分。這是當時的報價。檢查不會自動下單、覆寫裝置或嘗試改變解析度。

## 本機 Console 實機測試

正式版使用 `Dockerfile.cloud` 在 GitHub Actions 建立 Linux amd64 映像，再部署至 Cloud Run。測試以相同 Dockerfile 作為基底。第二層 `Dockerfile.vmos` 加入 SSH、ADB 和本次 Console 專用啟動入口。測試透過 `DRAPO_OCR=tesseract` 使用現有的日文及英文 Tesseract 辨識器。Mac 負責啟動 Docker 和 Safari，容器不需要 Apple Vision。

在 Mac 的專案根目錄以已安裝 Playwright 的 Node 環境執行以下離線演練。演練不讀取 VMOS 金鑰或連接手機。

```sh
python -m scripts.vmos_local --build
python -m unittest scripts.test_vmos_trial scripts.test_vmos_preflight tests.test_stream
```

實機訂單編號保存在不進 Git 的 `private/vmos-e2e/order.ref`。接續同一筆訂單時必須與 `order.lock` 一致。

本機實機入口使用獨立資料庫、一次性管理員登入及專用引繼表單。只有本機回環位址 18739 對瀏覽器開放。這次限定一張香港 V08 日租訂單，單價 100 美分，關閉續租。先核對 Wallet、SKU、庫存、備份批次、來源母機及已存在的裝置，再原子建立 `private/vmos-e2e/order.lock`。訂單回覆不明時按原單號查詢。保留這個檔案，避免重複租機。容器結束後登入狀態及記憶體內的引繼資料會消失，租機仍按原租期到期。

本機測試共用 Console 的 session、一次性登入、權限檢查及 CSRF。專用網址和工作執行緒只在本機測試映像啟用。這條路徑尚未接到正式租戶排程和 Web、Worker 分離架構。刷本只試初始草原一場，使用本地兩次 OCR 與畫面核對，沒有呼叫 Vertex AI。引繼和扣款都不自動重送。

### 本次測試的繼續模式

`--live --resume` 沿用本機訂單紀錄和已完成的還原批次。只允許重新查詢指定訂單、裝置狀態、還原結果和操作該新機的 ADB。後端明確拒絕下單和重新還原。購買、還原、遊戲提交分別使用持久紀錄。送出遊戲認證前會建立 `submission.lock`。如送出結果不明，先在原機核對，切勿刪除紀錄重送。

本機覆核需要這次實機的空白表單及未輸入資料的編輯框樣本，這些參考圖片都只放在 `private/vmos-e2e`。測試的遊戲版本為 4.13.0。登入畫面有動畫，完整畫面 OCR 不能穩定識別標題按鈕。驗證過的空白樣本用來比對標題圖樣、輸入框及兩個標籤。編輯框的「確定」會隨鍵盤高度移動。資料填回遊戲之後，才核對兩欄和紅色 OK。

測試機的 Gboard 注音佈局會把 ADB 模擬按鍵轉為注音符號。`cmd clipboard help` 也沒有實作。這次透過已驗證的 [scrcpy 3.3.3 server](https://github.com/Genymobile/scrcpy/blob/v3.3.3/doc/build.md#prebuilt-server) 寫入剪貼簿及貼上。檔案只存於本機私人目錄，每次連線會核對官方雜湊。透過本機 SSH 轉發的 ADB 臨時執行，關閉畫面、聲音及剪貼簿自動同步。每次貼上後發送空字串覆蓋當前內容，不能保證清除每個輸入法的歷史紀錄。完成後中斷轉發，移除臨時元件，關閉該機 ADB。

## 上線前驗收順序

1. **既有子機與畫面。** 香港 V08 實測 720×1280。現有 drapo/adb_runtime.py 接受 540×1200、720×1600 或 1080×2400，輸入座標以 1080×2400 表示。先在授權的測試子機驗證真正的 20:9 畫面、狀態列、點擊映射及還原行為。不可直接拉伸截圖。若不能切換，需另校準 16:9。核對東京 Worker 至手機的畫面延遲、前景檢查和輸入時效。已測試的 asyncCmd 是非同步管理指令，仍未完成即時出牌驗證。
2. **持有人與憑證。** 月機備份含 Google 登入。只允許持有人指定的租戶使用，先在伺服器端綁定租戶、備份 ID、設備及訂單。備份名稱只用於查詢。Worker 金鑰需放在專用 Secret Manager 版本，Web 不可讀。上線前同步修改 infra/runtime/main.tf、release.py、review.py、IAM 和部署測試。不得將 Google 密碼或角色引繼資料傳入一般命令或日誌。
3. **日租子機。** 只可將香港 V08 還原至相同規格的 V08。月租與日租曾同為 configId 4。T04 計時機是不同規格。日後下單前重新確認費用與授權，每筆預留使用唯一且持久的 customOrderNo、autoRenew=false。下單結果不明先回查訂單。只允許覆寫該訂單分配的空白子機，禁止選中母機、其他租戶或歷史裝置。等待批次和單機成功後，另核對 padStatus=10 且 online=1。不可單憑批次完成發送操作。記錄租期並避免自動重購。
4. **角色交接。** 從桌面啟動 jp.co.asobism.drapoker。檢查通知請求和「機種変更はこちらから」，到達空白兩欄後交由持有人操作。此前驗證用的是 Game-Test，最新 NoNotify 未再次還原。不得假設登入永遠有效。持有人操作期間停止截圖。完成後核對正確角色再執行遊戲工作。
5. **接入與回退。** 在 portal/models.py、imports.py、providers.py、dispatch.py、jobs.py 及前端補齊相同的供應商與授權檢查，保留租戶 revision 和裝置鎖。先在一個指定租戶驗證，預設關閉。測試停止、超時、重啟、重送、租期結束、四機並發和跨租戶拒絕。失敗時停止新增派工，逐筆核對執行中訂單和到期時間，不自動轉往 Clousd 或刪機。main 推送會自動部署。

[官方 API 文件](https://cloud.vmoscloud.com/vmoscloud/doc/zh/server/OpenAPI.html) · [計價文件](https://cloud.vmoscloud.com/vmoscloud/doc/zh/server/pricing-and-billing.html)
