# Drapo 的 GitHub 部署

GitHub 只需要一個 **Actions Variable**，名稱是 `GCP_WIF_PROVIDER`。值是一行 Google Cloud 資源路徑。GitHub 每次執行才取得短期身分，毋須上載 Google 私鑰、密碼、登入 token 或 JSON 憑證。

**今次交付的是部署流程。** Draft PR 只做離線檢查。合併後仍須手動執行預覽與確認，首次套用會建立五項基礎資源。現有 Dockerfile 執行離線出牌範例，這個版本尚未上線 Console、搬移用戶資料或啟動手機。

## 一次性連接 Google Cloud

1. 在 [Google Cloud Console](https://console.cloud.google.com/home/dashboard?project=drapo-prod-12345) 核對 `drapo-prod-12345` 是為 Drapo 新建並已啟用計費的獨立專案。若名稱不符或已有其他應用、同名角色或共用身分池，請先停下來。腳本不會建立專案或綁定付款帳戶。
2. 以這個專案的管理員身分開啟 [Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345)，用選單的 Upload 上載已審閱的 [bootstrap.sh](bootstrap.sh) 到家目錄。在 Cloud Shell 貼上以下一行，核對專案後輸入完整 ID 確認。此步驟會變更 Google Cloud 設定，毋須把管理員登入交給 GitHub。

```bash
bash ~/bootstrap.sh setup
```

此步驟毋須安裝 Terraform。若舊版腳本曾因為找不到 Terraform 或 `prod/default.tfstate` 而停止，可直接重跑新版，保留現有 bucket。

3. 複製最後一行到 [GitHub → Settings → Secrets and variables → Actions → Variables](https://github.com/charleskan/dragon-poker-agent/settings/variables/actions)，按 **New repository variable**，名稱填 `GCP_WIF_PROVIDER`，值貼上剛才整行。格式如下，專案編號由腳本查找。

```text
projects/<專案編號>/locations/global/workloadIdentityPools/drapo-actions/providers/github
```

如已由專案管理員按這份腳本建立信任關係，直接做第 3 步。任意其他專案的 provider 或 GitHub 的 OIDC token 都無法代替此路徑。Google 權限傳播可能需時，如遇剛建立的身分尚未生效，稍後用同一份腳本重試。

## 單獨啟用每月電郵提醒

在 [Cloud Shell](https://shell.cloud.google.com/?project=drapo-prod-12345) 上載最新的 [bootstrap.sh](bootstrap.sh)。如果檔名是 `drapo-bootstrap.sh`，執行以下指令。若使用原檔名，將指令中的檔名換成 `bootstrap.sh`。

```bash
bash ~/drapo-bootstrap.sh budget
```

核對專案、幣別和門檻後，輸入 `drapo-prod-12345` 確認。腳本會啟用 Cloud Billing Budget API，只為這個專案建立一份每月預算。此步驟獨立於 `setup` 和 Terraform，使用執行者的 Google 權限，無須給 GitHub 計費權限。

| 帳單幣別 | 扣除抵免後的每月實際支出提醒門檻 |
| --- | --- |
| USD | 5、10、20、30 |
| HKD | 39、78、156、234（固定約數，沒有自動換匯） |

若無法讀取幣別，請按帳單選 USD 或 HKD，Google 會在建立時驗證。其他幣別會中止。腳本會先查詢專案的現有預算，遇到同名預算只會核對設定，不會覆寫或重複建立。可以在 Google Cloud Console 的 **Billing → Budgets & alerts** 核對 `Drapo monthly email (drapo-prod-12345)`。

Google 會在支出達到門檻時寄電郵給這個專案的所有 **Project Owner**。帳單資料可能延遲數小時。提醒不會停機或限制支出，亦不包括 Clousd 收費。詳見 [Cloud Billing 電郵收件人](https://docs.cloud.google.com/billing/docs/how-to/budgets-notification-recipients)及 [Budget API 費用](https://docs.cloud.google.com/billing/docs/how-to/budget-api-setup)。

## 部署時只用 GitHub

手動流程須先進入預設分支 `main`。合併本身不會套用 Terraform。

1. 由儲存庫擁有人開啟 [Actions](https://github.com/charleskan/dragon-poker-agent/actions)，選 **Drapo 1 · 預覽變更**，選 `main` 後按 **Run workflow**。在 Summary 核對版本、資源與費用影響，完整差異在執行日誌。沒有變更便可結束。
2. 同意才按 **Drapo 2 · 確認部署**，選 `main` 並貼上 Summary 的確認碼。這是本次變更的指紋。程式會重新計劃，只套用同一版本、同一專案編號及相同內容的本次計劃。有變動須重新預覽。流程會拒絕刪除、取代及名單以外的資源。

首次預覽會先核對 GCS 版本記錄，只有空白目錄才使用 CI 暫存目錄預覽。首次確認部署由套用身分初始化遠端 state。網絡錯誤、權限不足或只有舊版本時會中止。

首次預覽應有一個 Artifact Registry 映像倉庫、一個禁止公開存取的範本 bucket，以及三個空的 Secret Manager 項目。密鑰內容不會進入 Terraform。儲存、網絡、日誌及 GitHub Actions 分鐘可能計費。

## 權限與停用

- `bootstrap.sh setup` 只供擁有人執行。它啟用 API，建立獨立的版本化 Terraform state bucket、角色及四個服務帳戶，再建立專用 Google Workload Identity Pool 和 GitHub OIDC provider。不要在這個 pool 新增其他 provider。
- Google 信任條件只接受倉庫 ID `1497098712`、擁有人及執行者 ID `71898304`、`main` 和兩個指定的手動 workflow。PR 檢查沒有 Google 憑證。預覽只讀資源及 state，套用可管理專用 bucket 的 state 物件，有建立指定類別基礎資源及更新 Cloud Run 的權限。兩者均無修改 IAM、讀取密鑰值或執行手機 Job 的直接權限。
- 套用身分可以指定 Web 及 Worker 兩個運行帳戶。部署程式能間接使用運行帳戶的權限，請保護 main，審閱 workflow、映像及 Terraform 變更後才確認。確認碼用於偵測變更，不代表另一位審批人。
- Web 只獲 Django 及資料庫密鑰讀取權，另有本專案的 `run.jobs.run` 權限，適用於專案內所有 Job。請只在此專案放置 Drapo 工作。Worker 只獲資料庫、Clousd 密鑰及私人範本讀取權。只在 Secret Manager 內建立密鑰版本。
- 需要暫停新授權時，在 Google Cloud 的 IAM → Workload Identity Federation 停用 `drapo-actions` pool。已發出的短期憑證到期前可能仍有效。另可在 GitHub 停用兩個手動 workflow。

## 上線前仍需完成

`release.json` 現為 `null`，兩個 Cloud Run 資源都未啟用。這可避免誤用舊 Dockerfile。切勿以清空此檔作下線操作，流程會拒絕刪除。

1. 將 Console 改成在容器內監聽 `0.0.0.0:8080`，同源提供 UI 及 API。改用外部 PostgreSQL、穩定的 Django secret、持久化資料及資料庫遷移。現有本機 SQLite 及背景執行緒無法跨執行個體維持一致。
2. 將工作分派至獨立 Job，以資料庫領取已確認的工作，避免使用需額外權限的執行參數覆寫。補上停止、超時關機及租戶互斥，驗證 Linux OCR、私有樣本與 WebRTC。Job 平台超時為六小時，應用需預留關機時間。部署本身沒有排程或執行 Job。
3. 準備可用的 Web 及 Worker 映像，分別發佈到東京倉庫 `drapo/web`、`drapo/worker`。目前 workflow 不會建置映像或建立 PostgreSQL。設定私有 HTTPS 存取與使用者授權，核對 Secret Manager 的版本號。Cloud Run 會保留 IAM 驗證。
4. 在另一個 PR 更新 `release.json`，用物件提供 `web_digest`、`worker_digest`（完整 sha256）、`origin`（HTTPS）、`db_version`、`django_version`、`clousd_version`（正整數）。屆時預覽會多兩個 Cloud Run 資源。

[Google Cloud 的 GitHub 身分聯邦設定](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines) · [Terraform GCS backend](https://developer.hashicorp.com/terraform/language/backend/gcs) · [GitHub 手動執行流程](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)
