# Drapo 私人雲端部署

專案固定為 `drapo-prod-12345`，編號 `481892049079`。Web 和共用 Worker 在東京，Neon Free PostgreSQL 在新加坡。GitHub 使用 OIDC 短期身分。PR、合併和一次性設定都不會部署或開手機。

## 一次性設定

1. 用自己的帳戶登入 [Neon Console](https://console.neon.tech/)，確認有 **Free** 組織。準備一把可在設定後立刻撤銷的 [Personal API Key](https://neon.com/docs/manage/api-keys)，以及自己的 Clousd API key。請勿貼到對話、GitHub、原始碼或命令列。
2. 在 Mac 專案根目錄執行 `python3 infra/package.py` 會在「下載項目」產生兩個檔案。如果已有這一版的檔案，可以略過這步。
3. 打開 [本專案的 Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345)，選右上角 **⋮ → Upload**，將 **drapo-setup.py** 上載到家目錄。只有這個檔案要上載。開啟終端機，執行下列命令。

```sh
python3 ~/drapo-setup.py
```

4. 核對專案編號後輸入 `drapo-prod-12345`。按提示分別輸入臨時 Neon key 和 Clousd key。輸入會隱藏。腳本只選 Free 組織，建立同名新加坡專案、`drapo` 資料庫、`drapo_owner` 和自動生成的密碼。完成 Neon 步驟後立即在 Neon Console 撤銷臨時 key。失敗或取消也請撤銷。
5. 核對 [Actions Variables](https://github.com/charleskan/dragon-poker-agent/settings/variables/actions) 已有 `GCP_WIF_PROVIDER`。只需以下資源路徑，無須上載任何 GCP JSON key。

```text
projects/481892049079/locations/global/workloadIdentityPools/drapo-actions/providers/github
```

設定可重跑。若 Neon 已有同名專案，請先核對是自己上次建立的專用資料庫，再輸入它的 Neon project ID。重名、區域不符、清單不完整或密鑰最新版本停用時會停止。已啟用的版本會保留。腳本使用 Cloud Shell 內置的 Python 和 gcloud，Terraform 只在 GitHub Actions 執行。

### 密鑰由誰保管

[Secret Manager](https://console.cloud.google.com/security/secret-manager?project=drapo-prod-12345) 保存四個密鑰。[Cloud Run 啟動時](https://docs.cloud.google.com/run/docs/configuring/services/secrets) 按版本注入，Terraform state 和 GitHub 只持有名稱及版本號。

| 密鑰 | 來源與用途 | 可讀取的執行身分 |
| --- | --- | --- |
| `drapo-database-url` | Neon 產生的直接連線網址，包含主機、資料庫、帳戶和密碼。使用 TLS 驗證伺服器及 channel binding | Web、Worker |
| `drapo-clousd-api-key` | Cloud Shell 隱藏輸入，供手機管理和畫面連線使用 | Worker |
| `drapo-django-secret` | 腳本隨機產生，用於網頁簽署 | Web |
| `drapo-initial-admin` | 腳本隨機產生，只在空白資料庫建立首個管理員 | Web |

資料庫從空白開始，沒有搬移 Mac 上的帳號、私人圖像或歷史資料。日後輪換密鑰時，請先在供應商及 Secret Manager 完成更新，再預覽和套用新版本。重新部署不會重設已有的管理員密碼。

## 經 GitHub 部署

先審核 PR，待你決定合併到 `main` 後，才會有以下兩個手動流程。GitHub Actions 只允許指定擁有人從 `main` 啟動。

1. 在 [Actions](https://github.com/charleskan/dragon-poker-agent/actions) 選 **Drapo 1 · 建置映像及預覽變更**，選 `main`，按 **Run workflow**。這一步會寫入 Artifact Registry，每個 commit 使用一個不可改寫的標籤。Web 和 Worker 共用同一個 digest。查看 Summary 和 Terraform 差異。沒有變更可以結束。
2. 同意變更後才執行 **Drapo 2 · 確認部署**，選同一分支，貼上 Summary 的 64 位確認碼。這會重新計劃，核對 commit、專案、映像、密鑰版本和完整差異。任何變動都需重新預覽。流程拒絕刪除、取代、開放匿名存取或加入其他資源。
3. 部署後在 Mac 雙擊 **drapo-console.command**。它使用現有 Google Cloud CLI 登入身分，須有該服務的呼叫權。登入已過期時可在 Mac Terminal 執行 `gcloud auth login`。瀏覽器會開 [本機私人入口](http://localhost:8732)，請用 Chrome。只有本機的這個連接埠接收瀏覽器請求，上游固定為指定專案的 HTTPS 服務。關閉終端機只會中斷本機入口。
4. 在 [初始管理員密碼](https://console.cloud.google.com/security/secret-manager/secret/drapo-initial-admin/versions?project=drapo-prod-12345) 查看啟用版本的值，用帳戶 `admin` 登入，立即在個人設定更改密碼。其他使用者也要有 Google Cloud Run 呼叫權和自己的 Drapo 帳戶。
5. 建立租戶並填遊戲角色名稱。可以先按「檢查記憶」，這只查資料庫。若要實際使用，先在「租戶管理」預留專用手機。由持有人明確確認開機後，在 Clousd 手機自行登入 Google Play、安裝、完成遊戲更新及引繼。進入角色首頁後才按確認。首次實測建議一部手機、一輪、SP 關閉，最後核對裝置是否已關機。

### 權限及狀態

- [bootstrap.sh](bootstrap.sh) 由專案擁有人建立 API、版本化私人 Terraform state bucket、東京映像倉庫、密鑰容器、OIDC 信任及 IAM。已設的電郵預算保持不變。GitHub 不會取得修改 IAM 或讀取密鑰值的直接權限。
- [OIDC 信任](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines) 限定倉庫 ID `1497098712`、擁有人及執行者 ID `71898304`、指定的 workflow 路徑、手動執行和 `main`。PR 檢查沒有 GCP 憑證。`publish` 只可寫入指定倉庫。`plan` 讀取 metadata 及 state。`apply` 可寫入 state、建立或更新 Cloud Run，並附加兩個執行身分。**有部署權的程式能間接使用執行身分的權限**，請保護 main 和審核 Dockerfile、workflow 及應用程式。
- [Terraform](main.tf) 只建立 `drapo-web` 服務和 `drapo-worker` Job。第一次預覽先檢查 GCS 版本，確認空白後用暫存狀態。首次套用會先核對確認碼，才初始化 `gs://drapo-prod-12345-terraform/prod/default.tfstate`。只有舊版本、鎖定檔或權限錯誤時不會當成全新環境。
- Web 啟動時透過 PostgreSQL advisory lock 執行 Django migrations，完成後才接受連線。Web 在專用專案獲授 `run.jobs.run`，程式只呼叫固定的 `drapo-worker`，不能覆寫 Job 參數。此角色套用在專案層級，請避免在同一專案建立無關 Job。
- Web 不會直接連 Clousd。讀取可用裝置會喚起 Worker，只回傳過濾後的清單。工作、停止指令和心跳經 PostgreSQL 傳遞。單次執行最多同時服務四部手機，沒有待辦時退出，不會定時開機。保留既有的六小時 Job 時限，提前兩分鐘預留清理時間。中斷的工作不會自動重送，請在 Clousd 核對電源。

## 選單如何學習

Worker 先檢查遊戲前景、角色、時序和穩定畫面。從允許的標籤區域計算梯度方向直方圖向量，按角色和情境比對 Neon 記憶。新選單可透過 [Gemini 3.1 Flash-Lite](https://docs.cloud.google.com/gemini/platform/models/gemini/3-1-flash-lite) 判讀裁剪後的標籤。使用 [Worker 身分](https://docs.cloud.google.com/gemini/platform/models/access-control)，無須 Gemini key。[全球端點](https://docs.cloud.google.com/gemini/platform/resources/locations) 可能在東京以外處理資料。

模型只可回答畫面類別。Worker 核對最新畫面、按鈕、角色、所選關卡、有效期和 STP。操作獲手機確認並出現預期的穩定後續畫面，才會在工作結束時保存視覺向量和轉移結果。每個角色最多保留 128 筆。記憶表不儲存原圖、點擊座標或模型原文。角色綁定會另外保存原有的名稱局部特徵。

出牌、Poker Engine 和 SP 留在 Worker。雲端不需要 `private/pve`、`private/quests` 或 `private/web-capture`。只支援有安全規則的日版 20:9 介面，清楚的標籤及指定角色是操作前提。Google Play 登入、轉移、付款、更新提示或未知按鈕不會交模型操作。缺少獨立的 W 合體校準時會停用該策略。新介面的實機準確度仍需驗證。

## 費用與提醒

- [Cloud Run](https://cloud.google.com/run/pricing) Web 最低為零實例。Worker 執行期間使用 2 vCPU、4 GiB，等待或掃描期間也計時。網絡、跨區資料傳輸和日誌可能另計。
- [Neon Free](https://neon.com/pricing) 選用[新加坡](https://neon.com/docs/introduction/regions)，預設固定 0.25 CU。活躍工作會定期存取資料庫。沒有工作且畫面閒置一分鐘後，Web 暫停輪詢。
- [Gemini 按量收費](https://cloud.google.com/vertex-ai/generative-ai/pricing)，每次工作預設最多 24 次新畫面判讀。已核對的記憶可重用。預覽不呼叫模型。
- [Artifact Registry](https://cloud.google.com/artifact-registry/pricing) 會累積不同版本的映像。[Secret Manager](https://cloud.google.com/secret-manager/pricing) 按有效版本及操作計算，[Cloud Storage](https://cloud.google.com/storage/pricing) 保存 state 版本。免費額度可能在同一帳單帳戶共用。GitHub Actions、Clousd 和 Neon 的費用分開計算。
- 現有每月實際支出電郵提醒為 HKD 39、78、156、234。預算只用於提醒，帳單資料有延遲，不會自動停機。需要重查可在 Cloud Shell 執行 `bash bootstrap.sh budget`，同名設定只核對、不覆寫。詳見 [Cloud Billing 收件人](https://docs.cloud.google.com/billing/docs/how-to/budgets-notification-recipients)。

## 離線驗證

[PR 檢查](../.github/workflows/drapo-checks.yml) 使用 Terraform mock provider、模擬供應商、合成畫面、SQLite 及測試用 PostgreSQL。容器測試會在內部 Docker 網絡檢查 TLS、首次登入、改密碼、重啟、空白記憶及無工作時退出。測試不會啟動手機、建立 Neon 或呼叫 Gemini。
