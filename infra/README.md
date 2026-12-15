# Drapo 雲端部署

專案固定為 `drapo-prod-12345`，編號 `481892049079`。Web 和共用 Worker 在東京，Neon Free PostgreSQL 在新加坡。GitHub 使用 OIDC 短期身分。指定擁有人更新 `main` 會觸發自動部署。PR 檢查和一次性設定不會部署。部署只設定服務及工作，不執行 Worker 或開手機。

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

[Secret Manager](https://console.cloud.google.com/security/secret-manager?project=drapo-prod-12345) 保存五個密鑰。首四個在 [Cloud Run 啟動時](https://docs.cloud.google.com/run/docs/configuring/services/secrets) 按版本注入，Terraform state 和 GitHub 只持有名稱及版本號。

| 密鑰 | 來源與用途 | 可讀取的執行身分 |
| --- | --- | --- |
| `drapo-database-url` | Neon 產生的直接連線網址，包含主機、資料庫、帳戶和密碼。使用 TLS 驗證伺服器及 channel binding | Web、Worker |
| `drapo-clousd-api-key` | Cloud Shell 隱藏輸入，供手機管理和畫面連線使用 | Worker |
| `drapo-django-secret` | 腳本隨機產生，用於網頁簽署 | Web |
| `drapo-initial-admin` | 腳本隨機產生，只在空白資料庫建立首個管理員 | Web |
| `drapo-google-play` | 管理員在 Console 儲存，專供安裝遊戲。密鑰值不經 CI 或 Terraform | Worker |

資料庫從空白開始，沒有搬移 Mac 上的帳號、私人圖像或歷史資料。輪換首四個密鑰時，請先在供應商及 Secret Manager 完成更新，再執行部署流程。重新部署不會重設已有的管理員密碼。

### 舊專案加入 Google Play 帳號

新版 `setup` 已包含下列設定。舊專案只須由擁有人在 [Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345) 執行一次。密鑰如已存在，請核對名稱並略過第一行。這三行不會輸入帳密或啟動手機。

```sh
gcloud secrets create drapo-google-play --project=drapo-prod-12345 --replication-policy=automatic
gcloud secrets add-iam-policy-binding drapo-google-play --project=drapo-prod-12345 --member=serviceAccount:drapo-web@drapo-prod-12345.iam.gserviceaccount.com --role=roles/secretmanager.secretVersionAdder
gcloud secrets add-iam-policy-binding drapo-google-play --project=drapo-prod-12345 --member=serviceAccount:drapo-worker@drapo-prod-12345.iam.gserviceaccount.com --role=roles/secretmanager.secretAccessor
```

[這兩個 IAM 角色](https://docs.cloud.google.com/secret-manager/docs/access-control) 都只套用於 `drapo-google-play`。Web 在收到管理員的 HTTPS 提交時處理明文並[新增版本](https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets/addVersion)，不能從 Secret Manager 讀回帳密。Worker 在建立新機前核對設定，登入時讀取最新版本。更新 Google Play 帳號無須部署，舊手機的登入狀態不會自動改變。新版本不會刪除舊版本，核實後請在 Secret Manager 管理不再使用的版本。

## 經 GitHub 部署

指定擁有人合併 PR 或直接推送到 `main` 後，[部署工作流程](../.github/workflows/drapo-apply.yml) 會自動執行。推送到其他分支不會部署。每次更新 `main` 都有機會產生 Actions、映像儲存及 Cloud Run 使用費，請在合併前檢查程式和基礎設施變更。

1. GitHub Actions 先在無 GCP 權限的工作執行測試。通過後，建置映像並將不可改寫的 commit 標籤發佈至東京 Artifact Registry。Web 和 Worker 共用同一個 digest。
2. 唯讀的 `plan` 工作核對兩個資源，將計劃摘要傳給同一次執行的 `apply` 工作。若沒有變更，便會跳過套用。部署前會再次計劃，核對提交、專案、映像、密鑰版本、變更內容和最新的 `main`，只套用核對過的計劃檔。內容改動、刪除、取代、匿名存取、運算資源規格不符或額外資源都會令工作停止。遇到舊版本或計劃不符，請確認變更後由最新的 `main` 重跑整個流程。
3. 到 [Drapo Console](https://drapo-web-481892049079.asia-northeast1.run.app/) 登入。此專案由擁有人另行設定 Web 的 `allUsers → roles/run.invoker`，登入頁可公開存取。租戶、帳號、引繼及手機操作仍需 Drapo 登入及授權。這項 IAM 綁定不歸 Terraform 管理。若使用私人入口，可透過 Mac 的 **drapo-console.command** 及有呼叫權限的 gcloud 帳戶開啟本機代理。
4. 首次使用時在 [初始管理員密碼](https://console.cloud.google.com/security/secret-manager/secret/drapo-initial-admin/versions?project=drapo-prod-12345) 查看啟用版本的值，用 `admin` 登入，立即在個人設定更改密碼。管理員在「租戶管理 → Google Play」儲存可下載日版遊戲的專用 Google 帳號。網頁顯示最近一次成功儲存的時間，實際登入在需要安裝遊戲時才進行。
5. 建立租戶、填寫遊戲角色名稱及指定持有人，預留一部專用手機。已由 Drapo 自動建立的舊版預留，請在「帳號總覽」核對裝置及控制權後按「啟用自動安裝」。這步沿用原機，不會開機。詳見[玩家引繼](../WEB.md#雲端-console-引繼)。只有持有人確認開機才開始使用 Clousd 餘額。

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
