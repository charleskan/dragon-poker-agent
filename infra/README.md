# Drapo 私人雲端部署

[正式站操作](../CONSOLE.md) · [管理員授權及引繼](VMOS.md) · [MCP 唯讀診斷](../CONSOLE.md#用紀錄-id-診斷工作)

專案固定為 `drapo-prod-12345`，編號 `481892049079`。Web 和共用 Worker 在東京，Neon Free PostgreSQL 在新加坡。GitHub 使用 OIDC 短期身分。指定擁有人更新 `main` 會觸發自動部署。PR 檢查和一次性設定不會部署。部署只設定服務及工作，不執行 Worker 或開手機。

## 一次性設定

1. 用自己的帳戶登入 [Neon Console](https://console.neon.tech/)，確認有 **Free** 組織。準備一把可在設定後立刻撤銷的 [Personal API Key](https://neon.com/docs/manage/api-keys)，以及自己的 Clousd 和 OpenRouter API key。請勿貼到對話、GitHub、原始碼或命令列。
2. 在 Mac 專案根目錄執行 `python3 infra/package.py` 會在「下載項目」產生兩個檔案。如果已有這一版的檔案，可以略過這步。
3. 打開 [本專案的 Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345)，選右上角 **⋮ → Upload**，將 **drapo-setup.py** 上載到家目錄。只有這個檔案要上載。開啟終端機，執行下列命令。

```sh
python3 ~/drapo-setup.py
```

4. 核對專案編號後輸入 `drapo-prod-12345`。按提示依次輸入臨時 Neon key、Clousd key 和 OpenRouter key。輸入會隱藏。腳本只選 Free 組織，建立同名新加坡專案、`drapo` 資料庫、`drapo_owner` 和自動生成的密碼。完成 Neon 步驟後立即在 Neon Console 撤銷臨時 key。失敗或取消也請撤銷。
5. 核對 [Actions Variables](https://github.com/charleskan/dragon-poker-agent/settings/variables/actions) 已有 `GCP_WIF_PROVIDER`。只需以下資源路徑，無須上載任何 GCP JSON key。

```text
projects/481892049079/locations/global/workloadIdentityPools/drapo-actions/providers/github
```

6. 首次部署前，請按 [VMOS 設定](VMOS.md) 建立 Worker 的 VMOS 專用密鑰版本。Cloud Shell 腳本會建立密鑰容器及存取權。
7. 由舊版升級時，部署前請重跑新版設定腳本，補齊引繼碼查重密鑰及 [OpenRouter 密鑰](#設定-openrouter)。已有引繼資料的專案，部署後須[補建引繼碼索引](#補建引繼碼索引)一次。

設定可重跑。若 Neon 已有同名專案，請先核對是自己上次建立的專用資料庫，再輸入它的 Neon project ID。重名、區域不符、清單不完整或密鑰最新版本停用時會停止。已啟用的版本會保留。腳本使用 Cloud Shell 內置的 Python 和 gcloud，Terraform 只在 GitHub Actions 執行。

### 密鑰由誰保管

[Secret Manager](https://console.cloud.google.com/security/secret-manager?project=drapo-prod-12345) 保存七個必要密鑰。[Cloud Run 啟動時](https://docs.cloud.google.com/run/docs/configuring/services/secrets) 按版本注入，Terraform state 和 GitHub 只持有名稱及版本號。

| 密鑰 | 來源與用途 | 可讀取的執行身分 |
| --- | --- | --- |
| `drapo-database-url` | Neon 產生的直接連線網址，包含主機、資料庫、帳戶和密碼。使用 TLS 驗證伺服器及 channel binding | Web、Worker |
| `drapo-transfer-lookup-key` | 腳本隨機產生 32 位元組，注入 `DRAPO_TRANSFER_LOOKUP_KEY`，供 HMAC 檢查重複引繼碼 | Web、Worker |
| `drapo-clousd-api-key` | Cloud Shell 隱藏輸入，供手機管理和畫面連線使用 | Worker |
| `drapo-vmos-credentials` | [VMOS 操作員設定](VMOS.md)，使用本機受保護的憑證檔、備份 ID 及授權的日租機指紋 | Worker |
| `drapo-django-secret` | 腳本隨機產生，用於網頁簽署 | Web |
| `drapo-initial-admin` | 腳本隨機產生，只在空白資料庫建立首個管理員 | Web |
| `drapo-openrouter-key` | OpenRouter API key，注入 `OPENROUTER_API_KEY`，供 Jev 1.16 和 Gemini 4 Neon 判讀遊戲畫面 | Worker |

資料庫從空白開始，沒有搬移 Mac 上的帳號、私人圖像或歷史資料。輪換密鑰時，請先在供應商及 Secret Manager 完成更新，再執行部署流程。重新部署不會重設已有的管理員密碼。

### 補建引繼碼索引

Web 和 Worker 須沿用同一把查重密鑰。已有引繼資料的專案在新版部署及資料庫遷移完成後，執行以下 Worker 指令一次。腳本只為尚欠索引的記錄補建索引，不會連接 VMOS。更換查重密鑰須另行重建已有索引。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=backfill-lookups --wait
```

在 Worker 記錄確認 `Lookup backfill OK updated=<筆數> remaining=0`。已補建的記錄會略過。

### 設定 OpenRouter

所有 VMOS 刷關任務使用[共用串流控制器](VMOS.md#vmos-共用串流控制器)。刷關時優先重用已驗證的經驗，遇上陌生選單便交給 Gemini 4 Neon 使用工具操作。登入流程也會使用 [Jev 1.16](VMOS.md#vmos-畫面判讀)。手機操作由 Worker 執行。兩個模型共用 `OPENROUTER_API_KEY`，無須另設模型環境變數或授予 Google Cloud 模型推論權限。

1. 首次設定或升級時，由專案擁有人執行最新版 `drapo-setup.py`。腳本會建立 `drapo-openrouter-key`，缺少版本時以隱藏輸入收取金鑰，存入 Secret Manager。請使用單行金鑰，不含空格或換行。重跑不會覆寫現有版本。
2. 腳本只向 `drapo-worker@drapo-prod-12345.iam.gserviceaccount.com` 授予這個密鑰的 `roles/secretmanager.secretAccessor`。Web 不會取得金鑰。
3. CI 會核對最新版本狀態為 `ENABLED`，並把數字版本號固定在 Worker。無須設定 Jev 專用的 GitHub 變數。輪換後重新部署，已啟動的工作沿用原版本。

## 經 GitHub 部署

指定擁有人合併 PR 或直接推送到 `main` 後，[部署工作流程](../.github/workflows/drapo-apply.yml) 會自動執行。推送到其他分支不會部署。每次更新 `main` 都有機會產生 Actions、映像儲存及 Cloud Run 使用費，請在合併前檢查程式和基礎設施變更。

### 哪些檢查會執行

[分流規則](check_scope.py) 會逐一檢查新增、修改和刪除的路徑。PR 比對合併後的程式與 PR 基準。推送到 main 時，從最近十次執行找出上一次成功更新正式環境的提交，跳過預覽和只做檢查的執行。前次失敗、無法取得歷史、基準不是祖先、變更不明或手動執行時，一律採用完整檢查與 Terraform。

| 變更範圍 | 檢查 | 發佈 |
|---|---|---|
| 只有 `drapo/*.py` | SQLite、核心及容器 | 應用 |
| 只有已列入映像的前端資源 | JS 語法、API、瀏覽器及容器 | 應用 |
| 只有 Portal 程式 | SQLite、核心、PostgreSQL、瀏覽器及容器 | 應用 |
| 多類應用變更、資料庫遷移、Dockerfile.cloud 或套件 | 全部 | 應用 |
| 僅白名單內的文件或測試 | 文件只核對分流，測試執行相關套件 | 無 |
| `infra/`、工作流程或未知路徑 | 全部 | Terraform |

`required` 核對實際結果與預期的成功和略過項目。任一必要檢查失敗、取消或意外略過，都不會發佈。檢查工作不持有 GCP 身分，PR 不會上傳部署檔案。

### 映像與部署

1. 建置一次 Docker 映像，執行容器測試，核對 Docker image ID、OCI manifest、壓縮層和解壓後的雜湊。[分層發佈程式](layers.py) 依 1 MiB 分組。若東京倉庫曾確認相同的大層集合，交接檔只包含小層和中繼資料。首次、快取遺失、套件層改動或手動重跑會包含大層。打包檔只保留一天。
2. `publish` 按本次執行的 artifact ID 下載、校驗檔案，才取得發佈權限。首次發佈逐層查詢東京 Artifact Registry，只上傳缺少的內容，再登記不可改寫的 commit 標籤。若已略過的大層實際不存在，流程停止。請在最新 main 手動重跑完整流程。已發佈的提交沿用原有標籤。
3. [應用部署](deploy_app.py) 先核對兩個服務的現行版本、設定及密鑰版本，更新前再確認 main 和資源 etag。依序更新 Worker 和 Web 的映像，逐一等候就緒。若只完成其中之一，確認提交仍是 main 最新版本才重試。版本或設定不符、輪換密鑰時，請手動跑完整流程。需要回退程式時，在 main 還原相關提交並重新發佈。資料庫遷移須另行確認相容性。
4. 完整流程透過唯讀 `plan` 及獨立的 `apply` 再次核對計劃。Terraform 每次從本次提交讀取映像 digest，並重新讀取 Cloud Run 現況。計劃中 Web 和 Worker 必須同時指向這個 digest，避免把之前記錄在 state 的舊映像重新部署。若沒有變更便略過套用。兩條路徑共用部署鎖與現有權限，不會啟動手機工作。

### 部署後登入

1. 部署後在 Mac 雙擊 **drapo-console.command**。它使用現有 Google Cloud CLI 登入身分，須有該服務的呼叫權。登入已過期時可在 Mac Terminal 執行 `gcloud auth login`。瀏覽器會開 [本機私人入口](http://localhost:8732)，請用 Chrome。只有本機的這個連接埠接收瀏覽器請求，上游固定為指定專案的 HTTPS 服務。關閉終端機只會中斷本機入口。
2. 在 [初始管理員密碼](https://console.cloud.google.com/security/secret-manager/secret/drapo-initial-admin/versions?project=drapo-prod-12345) 查看啟用版本的值，用帳戶 `admin` 登入，立即在個人設定更改密碼。其他使用者也要有 Google Cloud Run 呼叫權和自己的 Drapo 帳戶。
3. 使用 [VMOS](VMOS.md) 時，在「我的遊戲帳號」按「新增遊戲帳號」，一次填寫顯示別名、引繼碼和引繼密碼，勾選同意後透過 HTTPS 一次提交，資料庫以明文保存遊戲引繼資料，再按「同步」完成首次綁定。下次登入可在該帳號卡片按「前往刷關」。詳見[玩家操作步驟](../CONSOLE.md#玩家)。舊有具名租戶沿用原有角色名稱核對流程。選 Clousd 時在指定裝置登入 Google Play、安裝、完成遊戲更新及引繼。先確認角色，再另外啟動刷關。

### 手動重跑和預覽

在 [Drapo · 測試及部署到東京](https://github.com/charleskan/dragon-poker-agent/actions/workflows/drapo-apply.yml) 選 `main`，按 **Run workflow** 即可重跑完整部署。例如輪換密鑰後可用這個方式套用新版本。只想查看計劃時勾選「只建置映像和預覽」，這仍會發佈映像。所有執行共用一組並行限制，執行中的部署不會被新提交中斷。

### 從舊版手動確認流程升級

已執行過舊版設定的專案，只需由擁有人在 [Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345) 更新一次原有 GitHub provider。保留原有的 `GCP_WIF_PROVIDER`、IAM 角色、密鑰和資料庫。已使用新版設定或完成這項更新可跳過。

```sh
gcloud iam workload-identity-pools providers update-oidc github \
  --project=drapo-prod-12345 \
  --location=global \
  --workload-identity-pool=drapo-actions \
  --attribute-condition="assertion.repository_id=='1497098712' && assertion.repository_owner_id=='71898304' && assertion.actor_id=='71898304' && assertion.ref=='refs/heads/main' && assertion.event_name in ['push','workflow_dispatch'] && assertion.workflow_ref=='charleskan/dragon-poker-agent/.github/workflows/drapo-apply.yml@refs/heads/main'" \
  --attribute-mapping="google.subject=assertion.sub,attribute.stage=assertion.sub.endsWith(':environment:drapo-publish')?'publish':(assertion.sub.endsWith(':environment:drapo-apply')?'apply':'plan')"
```

### 權限及狀態

- [bootstrap.sh](bootstrap.sh) 由專案擁有人建立 API、版本化私人 Terraform state bucket、東京映像倉庫、密鑰容器、OIDC 信任及 IAM。已設的電郵預算保持不變。GitHub 不會取得修改 IAM 或讀取密鑰值的直接權限。
- [OIDC 信任](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines) 限定倉庫 ID `1497098712`、擁有人及執行者 ID `71898304`、`main` 的 `drapo-apply.yml` 及 `push` 或 `workflow_dispatch` 事件。PR 及測試工作沒有 GCP 憑證。`drapo-publish` 環境使用 `publish` 身分，限於指定映像倉庫。`plan` 只讀取 metadata 及 state。`drapo-apply` 環境使用 `apply` 身分，可寫入 state、建立或更新 Cloud Run，並附加兩個執行身分。**有部署權的程式能間接使用執行身分的權限**，請保護 main 和審核 Dockerfile、workflow 及應用程式。
- [Terraform](main.tf) 只建立 `drapo-web` 服務和 `drapo-worker` Job。第一次預覽先檢查 GCS 版本，確認空白後用暫存狀態。首次套用會先核對自動產生的計劃摘要，才初始化 `gs://drapo-prod-12345-terraform/prod/default.tfstate`。只有舊版本、鎖定檔或權限錯誤時不會當成全新環境。
- Web 由 Uvicorn 執行 FastAPI。每個有訂閱者的程序共用一條 PostgreSQL LISTEN 連線。遷移 `0007_realtime` 在資料提交後送出範圍通知。瀏覽器以 SSE 接收已授權的快照。執行個體可同時容納 32 個 HTTP 請求，同步工作執行緒上限為 8。
- Web 啟動時透過 PostgreSQL advisory lock 執行 Django migrations，完成後才接受連線。Web 在專用專案獲授 `run.jobs.run`，程式只呼叫固定的 `drapo-worker`，不能覆寫 Job 參數。此角色套用在專案層級，請避免在同一專案建立無關 Job。
- Web 不會直接連 Clousd 或 VMOS。讀取可用裝置會喚起 Worker，只回傳過濾後的清單。工作、停止指令和心跳經 PostgreSQL 傳遞。單次執行最多同時服務四部手機，沒有待辦時退出，不會定時開機。保留既有的六小時 Job 時限，提前兩分鐘預留清理時間。中斷的工作不會自動重送，請在 Clousd 核對電源。

## 管理員 MCP 診斷

升級後，原有短期權杖須到「個人帳號 → MCP 連線」重新產生，並更新用戶端。每位管理員只有一枚有效權杖，不自動到期，登出不影響使用。手動撤銷、重發、帳號停用、失去管理權限或更改密碼都會令舊權杖失效。詳見[連線與撤銷權杖](../CONSOLE.md#連線與撤銷權杖)。

只有管理員可使用 [MCP 唯讀工具](../portal/mcp_server.py)。用「紀錄 ID」作為工作 UUID，也可從 `get_progress(game_id)` 取得最近一筆 `job_id`。以 `get_job_log(job_id)` 查看該工作及截圖可用狀態。`get_job_screenshot(job_id, incident_id)` 可讀取未過期的完整遊戲截圖，可能顯示角色名稱和狀態列。每項工作最多保留最近 32 張，最長可查看 7 天。詳見[紀錄 ID 查詢步驟](../CONSOLE.md#用紀錄-id-診斷工作)。

## 選單如何學習

[MenuSession](../portal/menu_session.py) 把操作和下一個觀察配對。手機收到手勢後，Worker 等到看見手牌或確認返回選單才把成功經驗寫入 [VisualTransition](../portal/visual_memory.py)。繞回原處或原畫面仍需修正時，對應操作會降權。

- **等待**會記錄畫面自然轉換所需的時間。戰鬥動畫按後繼狀態分別記下到手牌、穩定畫面或選單的平均時間，沿用同版本的公開記憶。動畫無須匹配單張特徵。新手牌可中斷等待，穩定的新畫面會先查記憶。無進展時交還 Gemini，逾時的等待經驗降權。
- **定位**沿用四區 HOG 特徵。Gemini 可以在同一次點擊附上目標框，Worker 保存遮罩後的局部灰階圖和框內點擊位置。重播時在新畫面找出唯一相符的目標，跟隨清單移位。
- **語義**由遷移 `0019_grounded_knowledge` 加入 Knowledge。每筆連到一個操作，記下來源畫面、意圖、目標和實際觀察到的目的地。例如「難度清單 → 選擇 $difficulty → 戰鬥」。兩個不同活動驗證相同關係後才能跨活動使用，活動和難度參數仍須符合本次任務。主卡組和 SP 按帳號、角色及指定組別分開。
- **同步**按遊戲版本與任務載入經驗。每輪完成且還有下一輪時，Worker 寫入本輪結果，再讀取新增或改動的資料，移除失效紀錄。最後一輪沿用任務收尾寫入。
- **成效**在管理員「任務診斷」或 MCP 的 `usage` 和 `usage_total` 查看。第 0 組代表準備及其他操作。比較相同活動每輪的 Gemini 呼叫、等待次數、費用和重播成功數，未報價的呼叫另計。
- **分輪統計**將導航接管率（已執行的導航重播 ÷ 導航重播和 Gemini 非等待導航呼叫總數）、戰鬥本機觀察佔比（無模型判讀中的觀察時間 ÷ 戰鬥與結算觀察時間）和重播成功率分開。斷線間隔不計，合計採用分子與分母各自加總。舊 MCP 欄位 system1_percent 仍沿用原本的次數公式。影像重送比例以重複影格編號計算。
- **活動掃描**沿用 Tenant.activities 儲存公開頁面指紋與資料。管理員可比較輸入 token、送圖與重複送圖次數、公共快取命中及新增難度數。沒有新增難度或報價不完整時，每個新增難度的成本留空。

同一畫面和動作出現不同的已核實結果，舊經驗會記一次失誤。連續兩次不符便停用，逾時或辨認失敗不計。超過 30 天未核實或活動已過期的經驗不再取用。Worker 啟動時刪除連續兩次核實錯誤、活動已到期或滿 90 天未核實的經驗。

出牌、Poker Engine 和 SP 留在 Worker。雲端不需要 `private/pve`、`private/quests` 或 `private/web-capture`。目前支援日版 20:9 介面。Gemini 可在非戰鬥導航時使用通用手勢。Google Play 登入、引繼憑證、付款和應用程式更新不屬於導航任務。缺少獨立的 W 合體校準時會停用該策略。新介面的實機準確度仍需驗證。

## 費用與提醒

- Jev 的選單導航、未知畫面判讀和 Gemini 的輔助判讀均按 OpenRouter 實際用量收費。每步導航、過場及重新判讀都可能產生請求。離線試跑不呼叫模型。
- [Cloud Run](https://cloud.google.com/run/pricing) Web 最低為零實例。Worker 執行期間使用 2 vCPU、4 GiB，等待或掃描期間也計時。網絡、跨區資料傳輸和日誌可能另計。
- [Neon Free](https://neon.com/pricing) 選用[新加坡](https://neon.com/docs/introduction/regions)，預設固定 0.25 CU。活躍工作會定期存取資料庫。前景分頁會保持 SSE 連線，可能延長 Web 和資料庫的活躍時間。頁面切到背景時會斷開連線，返回時重新同步。
- [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) 會累積不同版本的映像。[Secret Manager](https://cloud.google.com/secret-manager/pricing) 按有效版本及操作計算，[Cloud Storage](https://cloud.google.com/storage/pricing) 保存 state 版本。免費額度可能在同一帳單帳戶共用。GitHub Actions、Clousd 和 Neon 的費用分開計算。
- 現有每月實際支出電郵提醒為 HKD 39、78、156、234。預算只用於提醒，帳單資料有延遲，不會自動停機。需要重查可在 Cloud Shell 執行 `bash bootstrap.sh budget`，同名設定只核對、不覆寫。詳見 [Cloud Billing 收件人](https://docs.cloud.google.com/billing/docs/how-to/budgets-notification-recipients)。

## 離線驗證

[PR 檢查](../.github/workflows/drapo-checks.yml) 使用 Terraform mock provider、模擬供應商、合成畫面、SQLite 及測試用 PostgreSQL。容器測試會在內部 Docker 網絡檢查 TLS、首次登入、改密碼、重啟、空白記憶及無工作時退出。PR 不會上載供部署使用的映像檔。測試不會啟動手機、建立 Neon 或呼叫 Gemini、OpenRouter。

Python 工作按 Python 版本和全部 `requirements*.txt` 共用 pip 下載快取。瀏覽器工作按 Playwright 版本快取 npm 套件，有系統 Chrome 時直接使用，否則安裝並快取 Chromium。BuildKit 透過 GitHub Actions 快取 Docker 層。快取未命中時各組仍可獨立執行。若測試映像檔已過期，請重跑完整部署流程以重新產生映像檔。
