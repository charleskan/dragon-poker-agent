# 正式控制台的 VMOSCloud 手機

## V08 裝置池

[玩家操作步驟](../CONSOLE.md#玩家)。用戶可建立多個個人遊戲帳號，憑證跟隨持有人和遊戲帳號。只有其持有人可提交、替換或刪除。保存憑證的工作與手機任務分開，不查庫存或下單。舊版未使用的池內租機授權在遷移時取消，舊有專屬訂單和已匯入的原機獨立保留。舊池內角色須由本人重新保存才會啟用自動租機。

- 先用同一角色的原機，再用最久閒置、無待辦任務的合資格共用機。換角先還原指定母機備份，核對批次和上線狀態，再引繼並核對角色。已匯入的原機、母機和隔離的子機不會取用。
- 裝置池子機還原並確認引繼後，若辨認到 4.13.0 強制更新，會核對 Google Play 日版遊戲、開發者及「更新」按鈕，最多按一次。只在核實 4.14.0 後繼續。登入或付費提示不會自動處理。遊戲內只會確認一次已核對的 923 或 928 MB 資源下載。
- 未有可用裝置時，Worker 核對香港 Android 13 V08、每日 SKU 13、US$1 報價、備份、庫存及 VMOS 餘額，送單前再核對一次。每單只買一部，不續租。等待上一張訂單派機後才可新增訂單。回覆不明時隔離，禁止自動重複送單。管理員毋須批准，Owner 在 VMOS 處理充值。
- 初始草原會核對角色、關卡與 9 STP 費用。使用原有串流流程時，若漏掉通關動畫，必須確認本輪已出發、出牌已上場、角色和結算頁吻合，並以兩次讀數核實這關的 EXP +9 和金幣 +225。獎勵不同或辨認不清時停止。返回選單後才計入完成輪數。
- 同時最多 4 個手機工作。等候空位時，運行中的 Worker 約每 45 秒重新檢查報價。單次 Cloud Run 執行期限約 6 小時，結束後下次控制台請求可重新喚醒尚未執行的工作。已確認結算並關閉連線後才可換機續跑。原機剩餘 15 分鐘以內不再開始新刷關任務，還原或換角須預留超過 35 分鐘。
- 實機驗收先用同一持有人的可回復小號依次同步 A → B → A。核對裝置重用、每次還原、角色名牌、舊角色資料、剪貼簿及輸入記錄。確認原機仍能取得最新進度。母機包含 Google 登入，實機隔離尚待驗收，開放邀請前請核對使用授權與隔離效果。進行同步或刷關可能觸發真實租機費用。
- 瀏覽器用一次性 RSA-OAEP 公鑰提交，Web 不持有解密密鑰。Worker 用 AES-GCM 封存憑證，綁定角色、持有人、成員權限、共用範圍及當次授權。加密及去重 HMAC 密鑰由 HKDF 分別衍生。來源為 Worker 專用的 VMOS_CREDENTIALS 內的 poolKey，未另設時取 secret。輪換前需保留原衍生來源或安排重新保存。請勿輸出密文、金鑰或引繼內容。
- 回退時先暫停池內任務並確認 ADB 已關閉，保留新增欄位、資料表及訂單紀錄。禁止將已回收的舊指派手動寫回。回退到未支援個人帳號的版本前，先停用相關租戶。

## Jev 單輪刷關

所有 VMOS 遊戲帳號均預設使用以下流程。管理員只需在部署前[設定 OpenRouter](README.md#設定-openrouter)一次。

1. 在控制台選擇已綁定的遊戲帳號。如已暫停，先按「恢復管理」。
2. 選「初始草原」、1 輪、「只出牌」（SP 關閉），按「開始刷關」。實跑會消耗體力，亦可能產生租機及 API 費用。
3. 在工作進度查看「Jev 1.16 正在核對初始草原」。確認結算並返回選單後才算完成。

其他關卡、多輪任務或啟用 SP 的工作沿用原流程。多輪任務即使只剩一輪也不會切換至 Jev。

引繼及登入由原流程處理。核對角色後，Worker 遮蓋狀態列及角色名牌區，把其餘完整遊戲畫面經 OpenRouter 傳給 TypeSafe Jev 1.16（`typesafe/jev-1.16`）。畫面仍可能顯示隊友名稱及遊戲數值。若偵測到輸入欄、登入衝突或 API 錯誤，會停止操作，不會改用舊引擎重試。

每次判斷只發一個 API 請求。Jev 同時辨認場景、檢查各個候選操作及定位目標。Engine 只採用所選操作對應的判斷和位置，再截圖核對才操作。出牌時選最左邊可用的普通手牌，滑動後必須見到其他回合或攻擊結算才可再次出牌。若錯過通關動畫，還要確認本輪已出牌並轉入下一回合，以及 EXP 增加 9、金幣增加 225。

2026-12-17 在東京以遮罩後的實機截圖及變體測試。最後一批共 19 次 API 請求，包含重複畫面在不同階段的判斷。9 個操作的模擬點擊全部落在正確按鈕，1 次辨認到返回選單，9 個反例均被拒絕。模型請求耗時中位數 312 毫秒，未包括 ADB。這批共 46,493 個輸入 token，OpenRouter 回報 US$0.000976353。範圍涵蓋冒險選單、關卡、出發及結算。完整戰鬥流程以模擬回應測試，仍待真機驗證。

自己玩之前請按「暫停管理」，等工作結束再登入。要中止本次工作可按「立即停止」。關閉分頁不會取消任務，已送出的操作也無法撤回。

在專案根目錄執行離線測試，毋須金鑰或手機。

```sh
python -m unittest discover -s tests -p 'test_jev*.py'
python -m unittest scripts.test_jev_check
python manage.py test portal.test_vmos_jev --noinput
```

單張測試會呼叫計費 API，不操作手機。CLI 會直接傳送指定圖片，請先人工核對並遮去所有個人資料，切勿使用登入、引繼或含憑證的畫面。將 `OPENROUTER_API_KEY` 放在本人擁有的 `.env`（權限 `0600`），勿將金鑰貼入命令或提交至 Git。以下以已審核的出發確認畫面為例。

```sh
python -m scripts.jev_check --env-file .env --send confirm private/reviewed-confirm.png
```

## 舊有專屬裝置及已提交的訂單

以下只適用於原有專屬流程。舊的 Clousd 工作保留在原供應商。已提交的 VMOS 訂單只可核對同一筆結果。接回原機不會將其轉成共用機。

- **接回已引繼的原機**只列出已核對付款憑據、設備、建立與到期時間的香港 V08。請先核對角色及到期時間。禁止在原機執行購買、還原或再次引繼。到達遊戲首頁後按「核對並同步」。若 OCR 讀不清首次登記的名字，指定管理員須按遊戲名牌逐字輸入，Worker 會再讀兩次名牌。名牌不符請停止工作。已綁定及換機時不能用手動輸入取代原名牌。
- **新租 V08** 會先核對已指定的 NoNotify 備份、庫存、報價及餘額。管理員確認後只租一部香港 Android 13 V08，US$1、24 小時、不續租。只允許將已核對的備份還原至該訂單獲派的新子機。備份有專用 Google 登入，只限授權的租戶使用。
- **引繼**使用控制台的加密表單。只填遊戲引繼碼和引繼密碼。每個工作使用獨立金鑰，瀏覽器只提交密文，私鑰留在 Worker 記憶體。輸入透過核對雜湊的 scrcpy 元件，貼上後清空剪貼簿，輸入法仍可能留有紀錄。請勿在聊天、命令或日誌中提供密碼。
- **下載與刷關**只會自動確認一次已核對的 923 MB 下載和已識別的免費登入提示。綁定不會出發。刷關、同步、活動掃描沿用指定裝置，VMOS 的初始草原另有 V08 選單與體力檢查。
- **期限**工作結束時嘗試關閉 ADB，日租繼續至到期。請在到期前自行安排角色轉出。母機備份不含子機登入後的遊戲進度。

## 中斷與回復

按「繼續原工作」時，只以原訂單編號查詢。查不到回覆也不會重送付款。已送出還原時只查原批次，若批次編號遺失須到 VMOSCloud 核對，禁止再次覆寫。引繼和下載送出前先寫入紀錄。中斷後先核對原機及 ADB，再按已確認的遊戲進度繼續。服務不會自動改用 Clousd、刪機或增加租期。四個並發位置各用獨立的本機連接埠和暫存目錄。

## 正式專案設定

Google Cloud 專案管理員先完成 [IAM 設定](README.md)，再由已登入 gcloud 的可信任電腦執行一次下列命令。要匯入已核對的舊機才加上 `--reconcile private/vmos-e2e`。命令拒絕覆寫任何已存在的版本。

```sh
python -m infra.vmos_owner --key-file "$HOME/.config/dragon-poker-agent/vmos.env"
```

專用 Secret Manager 密鑰 `drapo-vmos-credentials` 包含 API 憑證、備份 ID 及允許接回的原機指紋。只有 Worker 獲授讀取權。CI 解析版本編號，Terraform 明確指定版本，Web 只請 Worker 傳回過濾後的選項。輪換時要保留尚在使用的備份與原機指紋。停用供應商前先停止新工作並核對已啟動的租期。

部署後可由有權覆寫 Cloud Run Job 參數的管理員執行下列唯讀檢查。檢查不領取佇列工作、不連接手機，也不執行訂單、還原或遊戲操作。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=vmos-check --wait
```

要確認東京 Worker 能否使用 Jev，可另行執行下列指令。`jev-check` 只支援 Worker，會將合成的「Loading...」畫面經 OpenRouter 傳給 Jev 作一次真實查詢，可能產生 API 費用。檢查不會連接 VMOS 或資料庫。執行記錄顯示 `Jev check OK wait` 或 `Jev check OK stop` 即表示通過。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=jev-check --wait
```

以下保留早期本機驗證紀錄，測試指令只適用於隔離的操作員環境。

## 2026-12-16 香港時間 21:43 的實機結果

已沿用 Rabbit Hole v7 記錄的香港 V08 日租子機，完成 923 MB 下載、核對角色首頁，並通關一次初始草原。未再下單、還原、引繼、續租或使用龍石。已關閉 ADB。角色仍在日租子機，母機備份不含這次引繼的角色。持有人須在 **2026-12-17 香港時間 19:24 前** 安排轉出，並依遊戲提醒自行處理 Passkey 和密碼。

| 實機項目 | 核對結果 |
| --- | --- |
| 入口 | 普通地下城 → 旅立ちエリア → 冒険をはじマローン！ → はじまりの草原 |
| 體力 | 出發前 855/855，關卡標示最多 9 STP。返回時 847/855，淨減 8。兩次讀數之間可能有自然回復。 |
| 戰鬥 | 一次出發，三次出牌均在場上確認，辨識到通關畫面。 |
| 結算 | 兩張 N 卡、18 EXP、225 キーン。按一次「次へ」後連續三次核對同一角色的組隊選單。 |

這次分段驗證實機。登入獎勵和公告逐頁核對，普通地下城清單需要捲到底。戰鬥由串流控制器完成。第一輪控制器看到通關後，因結算標籤偏移而停下，當時的完成計數為 0。修正上方標籤的 9 像素偏移後，沿用同一張結算頁核對「次へ」並確認返回，留下 `grass.complete`。完整串接以私人樣本離線重播，沒有再開第二場驗證。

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
python -m scripts.vmos_local --after-transfer
python -m unittest discover -s scripts -p 'test_vmos*.py'
python -m unittest discover -s tests
```

實機訂單編號保存在不進 Git 的 `private/vmos-e2e/order.ref`。接續同一筆訂單時必須與 `order.lock` 一致。

本機實機入口使用獨立資料庫、一次性管理員登入及專用引繼表單。只有本機回環位址 18739 對瀏覽器開放。這次限定一張香港 V08 日租訂單，單價 100 美分，關閉續租。先核對 Wallet、SKU、庫存、備份批次、來源母機及已存在的裝置，再原子建立 `private/vmos-e2e/order.lock`。訂單回覆不明時按原單號查詢。保留這個檔案，避免重複租機。容器結束後登入狀態及記憶體內的引繼資料會消失，租機仍按原租期到期。

本機測試共用 Console 的 session、一次性登入、權限檢查及 CSRF。專用網址和工作執行緒只在本機測試映像啟用。這條路徑尚未接到正式租戶排程和 Web、Worker 分離架構。刷本只試初始草原一場，使用本地畫面核對，沒有呼叫 Vertex AI。引繼和扣款都不自動重送。

### 本次測試的繼續模式

`--live --resume` 沿用本機訂單紀錄和已完成的還原批次。只允許重新查詢指定訂單、裝置狀態、還原結果和操作該新機的 ADB。後端明確拒絕下單和重新還原。購買、還原、遊戲提交分別使用持久紀錄。送出遊戲認證前會建立 `submission.lock`。如送出結果不明，先在原機核對，切勿刪除紀錄重送。

### 已完成引繼的原機

在 Apple Silicon 的本機測試可加 `--arm64`。例如 `python -m scripts.vmos_local --arm64 --build --after-transfer` 只會測試本機 Console。重啟後的表單不含引繼欄位，伺服器只接受本輪一次性確認，重送會回傳 409。

已確認引繼成功且尚未出發時，使用 `python -m scripts.vmos_local --arm64 --live --after-transfer`。此模式不接受母機參數或引繼憑證。本輪已有出發及返回紀錄，啟動器會在連線前停止。

1. 同一部 Mac 會核對 `order.ref`、`order.lock`、`clone.batch`、`v08pad` 和 `submission.lock`，再查詢訂單與還原批次。所有紀錄保留在權限 0700 的 `private/vmos-e2e`。
2. 換 Mac 且完全沒有原訂單紀錄時，僅可在已確認引繼、子機仍顯示 923 MB 對話框的情況下，用 `python -m scripts.vmos_handoff --paid-at "YYYY-MM-DD HH:MM:SS"` 唯讀查詢香港付款時間。它要求唯一一筆同秒 US$1 付款、唯一一部同秒建立且正好租一天的香港 V08，以及裝置狀態一致。這是以時間對照付款和裝置，沒有原自訂訂單號直接映射。只存時間及雜湊，接回前再次核對。不可與舊訂單紀錄混用。
3. 下載前核對提示文字、兩個按鈕、三位數及單位。進度停滯、輸入欄、未知提示或角色不符都會停止。已核對的免費登入獎勵及公告各只處理一次。選單中斷後靠本機保存的角色名稱小圖重新比對。出發前核對關卡名、完整「最大9消費」和 STP。OCR 不可靠時，只允許逐字匹配過的滿格樣本。
4. `download.lock` 和 `grass.lock` 分別在下載確認和關卡出發前建立。已有 `grass.lock` 時禁止重開，連線中斷也要先人工核對結果。保留所有紀錄，切勿刪鎖重試。只有看見通關、離開結算並核對到同一角色的返回選單才算完成。

校準檔案不進 Git 或映像。啟動器從相鄰的 `../dragon-poker-agent/private` 掛載 `pve` 和 `quests` 的指定檔案，以及 `samples/quest-start.png`、下載進度和錯誤樣本。923 MB 參考圖來自本機 `check-panel.png` 或 `samples/required-download.png`。本次額外用到 `after-bonus.png`、`after-reward.png`、`after-ticket.png`、`after-collab.png` 和 `stp-row.png`。這些是受控的私人樣本，缺少樣本時無法保證辨識相應畫面。

`python -m scripts.check_vmos_replay` 只用本機保存的畫面和暫存目錄，重播標題、下載、登入、捲動、重新啟動、體力檢查和結算。標題、出發和通關過場沿用舊錄製樣本，戰鬥出牌另由實機驗證。這個命令不讀 VMOS 金鑰，也不操作手機。

本機覆核需要這次實機的空白表單及未輸入資料的編輯框樣本，這些參考圖片都只放在 `private/vmos-e2e`。測試的遊戲版本為 4.13.0。登入畫面有動畫，完整畫面 OCR 不能穩定識別標題按鈕。驗證過的空白樣本用來比對標題圖樣、輸入框及兩個標籤。編輯框的「確定」會隨鍵盤高度移動。資料填回遊戲之後，才核對兩欄和紅色 OK。

測試機的 Gboard 注音佈局會把 ADB 模擬按鍵轉為注音符號。`cmd clipboard help` 也沒有實作。這次透過已驗證的 [scrcpy 3.3.3 server](https://github.com/Genymobile/scrcpy/blob/v3.3.3/doc/build.md#prebuilt-server) 寫入剪貼簿及貼上。檔案只存於本機私人目錄，每次連線會核對官方雜湊。透過本機 SSH 轉發的 ADB 臨時執行，關閉畫面、聲音及剪貼簿自動同步。每次貼上後發送空字串覆蓋當前內容，不能保證清除每個輸入法的歷史紀錄。完成後中斷轉發，移除臨時元件，關閉該機 ADB。

## 驗證範圍

本機重播使用先前保存的畫面，不能量度東京 Worker 在真實網絡的延遲。新租機、Clipboard 輸入、轉移和關卡消耗均需另外授權。執行唯讀檢查不會代替這些實機測試。

[官方 API 文件](https://cloud.vmoscloud.com/vmoscloud/doc/zh/server/OpenAPI.html) · [計價文件](https://cloud.vmoscloud.com/vmoscloud/doc/zh/server/pricing-and-billing.html)
