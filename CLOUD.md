# 在東京按需執行 Dragon Poker 控制程式

> 這頁只適用於舊版單機 Job。私人 Web 控制台、共用 Worker、Neon 和即場學習請使用 [Drapo 雲端設定](infra/README.md)。

**目前未部署。** Clousd 雲手機獨立保留遊戲資料。這個包讓有權限的 Google Cloud 專案用 [Cloud Run Jobs](https://docs.cloud.google.com/run/docs/create-jobs) 代替 Mac 進行辨識和出牌。每次手動執行才會開始一組有輪數上限的遊戲，沒有排程。Google Cloud 的建置、儲存和執行費與 Clousd 餘額分開計算。

## 部署前

- 使用本人管理、已開通計費的專案和有權限的部署身份。要有 [從原始碼建置及部署](https://docs.cloud.google.com/run/docs/deploying-source-code) 的權限，以及使用指定服務帳戶、查看專案和資源設定、上傳範本的權限。
- 準備同一專案的專用服務帳戶和 [Cloud Storage bucket](https://docs.cloud.google.com/run/docs/configuring/jobs/cloud-storage-volume-mounts)。bucket 在自身設定中啟用 [Public access prevention](https://docs.cloud.google.com/storage/docs/public-access-prevention)，服務帳戶僅需在此 bucket 讀取物件。為免牽涉無關資料，不要與其他用途共用。
- 在 [Secret Manager](https://docs.cloud.google.com/run/docs/configuring/jobs/secrets) 儲存名為 `clousd-api-key` 的密鑰，最新版本須已啟用。只授予該服務帳戶存取這個密鑰的權限。用只限指定手機及必要 API 的 [Clousd 金鑰](https://clousd.com/docs/api-keys/)。不要放進壓縮檔、命令列、對話或原始碼。
- 每部手機須已完成 Google Play 確認、教學、資源下載和角色首頁校準。每部只交給一個控制程式，執行前確認手機處於關機狀態。有同名的 `drapo-grassland` 任務時，部署會更新該任務的設定。

## 離線檢查

部署包包含裝置代號及名稱的局部圖像特徵，請保持私有。未包含 APK、原始截圖、錄影、個人金鑰或操作紀錄。先在 Mac 以 Python 3 檢查，或授權後[上傳到專案的 Cloud Shell](https://docs.cloud.google.com/shell/docs/uploading-and-downloading-files)，在空白工作目錄執行。

```sh
tar -xzf dragon-poker-cloud-v2.tar.gz
cd dragon-poker-cloud
python3 deploy.py --runs 1
```

預設只會核對檔案清單、雜湊和範本數量。新增、移除或修改任一檔案，核對均會失敗。

## 部署和執行

以下指令需獲得專案授權，並可能產生費用。填寫專案 ID、服務帳戶及 bucket 名稱。bucket 名稱不帶 `gs://`。

雲端預設 `DRAPO_SP=off`，仍會辨認手牌上的攻擊技能。若同一批手機均已核對第 1 至 4 格依次為「カード化UP2体」「スキル50%発動」「スキル絶対発動」「手札シャッフル3」，可在部署前設 `export DRAPO_SP=absolute`，讓全 CPU 戰鬥可選絶発。`both` 也允許洗牌 3。每次選技前仍會檢查 SP、隊友、時間、按鈕的文字和顏色。混合隊伍只會出牌。

```sh
export GCP_PROJECT='your-project-id'
export RUN_AS="drapo-runner@${GCP_PROJECT}.iam.gserviceaccount.com"
export DRAPO_ROUTE_BUCKET='your-dedicated-private-bucket'
python3 deploy.py --apply --runs 1
```

部署會先確認 bucket 所屬專案、禁止公開存取設定、服務帳戶與密鑰版本狀態。每部手機的 11 個特徵檔會放進一個新的批次目錄。任務以唯讀方式掛載該 bucket，最多四部手機平行執行，平台重試次數為零。只傳送 `app/` 給建置服務，範本不進入容器映像。部署本身不會開手機。

只有在確定要消耗 Clousd 餘額及遊戲體力時才[啟動一次任務](https://docs.cloud.google.com/run/docs/execute/jobs)。

```sh
gcloud run jobs execute drapo-grassland --project="$GCP_PROJECT" --region=asia-northeast1 --wait
```

首次執行時，先用一部測試手機跑一輪。每輪三場，最多 9 點體力。Cloud Run Logs 中 `confirmed_cards` 是畫面確認的出牌數，`completed` 是結算後已回到選單的輪數。雲端日誌可能含裝置代號和牌點，請限制讀取權限。

每次結束在 [Clousd](https://clousd.com/app/devices.php) 確認手機已關機。雲端強制中止、斷網或權限失效時，關機指令有機會未送達。不要在任務仍執行時同時開啟 Mac 的刷關程式。每次重新部署會產生新的版本和範本批次，確認沒有任務再用舊批次後才可自行清理。

實機測試在香港 Mac 連線至 Clousd 完成。東京至雲手機的網絡、WebRTC、雲端工作權限和關機流程仍需在授權專案驗證。
