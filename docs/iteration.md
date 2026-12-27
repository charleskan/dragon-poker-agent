# 實機迭代及獨立驗收

## 授權和範圍

管理員在控制台的「個人帳號 → MCP 連線 → 設定實機測試授權」指定一個已綁定的 VMOS 帳號及關卡。測試端點為 `/mcp/test`，使用獨立的短期 Bearer Token。控制台原本的唯讀權杖不能啟動測試。實機測試會使用原機、遊戲體力、已保存的主卡組和 SP 設定，並可能產生 Gemini 費用。

每批預設 3 輪，授權期間不限批次。若設定 Gemini 累計費用門檻，系統會在每批開始前檢查，最後一批仍可能超出門檻。達到費用門檻、原機不可用或授權失效時，先檢查控制台，不要自動換機、重新授權或改用其他帳號。撤銷權杖不會中斷已提交的工作。可從控制台立即停止。

## 預先分組

先執行 `python -m scripts.iterate --scope`，以測試 MCP 的 `get_test_scope` 核對已授權關卡、每批輪數、原機狀態和授權期限。查詢不會預約手機。`batch_stp` 是整批預算，未知時顯示 null。啟動前另核對原機目前體力足夠，這個查詢不會讀取即時體力。啟動時仍會再次核對原機及費用。先凍結各關卡舊版成功任務的每輪平均秒數。已有記憶的關卡標為 warm，真正首次探索才標 cold。holdout 是預先保留、沒有參與調整的另一個難度或關卡。只授權一個關卡時可以做診斷，不能宣稱通過獨立驗收。即使是不同難度也可能共用導航畫面，需另外說明泛化範圍。

把計畫存成 `private/trial.json`。以下為格式範例，請換成核准的關卡及實測基準。

```json
[
  {"stage":"development-id","cohort":"warm","baseline_seconds_per_round":260},
  {"stage":"development-id","cohort":"warm","baseline_seconds_per_round":260},
  {"stage":"reserved-id","cohort":"holdout","baseline_seconds_per_round":250}
]
```

## 執行及復原

在專案的 Python 環境執行下列命令，按提示輸入測試權杖或使用私密環境變數 `DRAPO_TEST_TOKEN`。不要把權杖寫入計畫、命令列或版本庫。

```sh
python -m scripts.iterate private/trial.json
python -m scripts.iterate private/trial.json --report
python -m scripts.iterate private/trial.json --stop
```

第一個命令會啟動真實任務。第二個只讀本機進度，第三個只停止該計畫已取得 ID 的任務。執行器一次只發一批，每 15 秒查看進度。連線中斷時重新執行同一命令。保留同名的 `.progress.json` 以重用已記錄的 nonce 或 Job ID。中止本機程序不會自動中止遠端工作。若收到新版本或新權杖，先核對舊任務已經結束，為下一次實驗另建檔案。

## 驗收與下一輪

先看未參與調整的關卡能否正確通關，另報首次探索和重複執行。`stage_seen_earlier` 表示同一關卡曾在這次輸入的紀錄出現，包括舊版。即使為 false 也須另查是否已有示範。不同難度共用介面時，不能推論新活動的表現。

再按版本、關卡及分組比較 `system2_usd_per_win`。分子包含該組所有 Gemini 報價，連失敗批次一併計入，分母是紀錄中的勝場。無勝場、勝場不合理或費用不全時顯示 null。以相同範圍及難度比較費用，最後查完成率與失敗原因。未知、歧義及缺乏可靠目標時保留模型介入。

舊版驗收欄位 `accepted` 供歷史比對。同一 Worker 版本連續三批均完成，完成輪數等於勝場且符合以下指標，最後三批同時包含 warm 及獨立 holdout 才通過。每輪 Gemini 最多 2 次及 US$0.02，導航接管率至少 90%，重播成功率至少 98%，每輪耗時不超過相同關卡基準的 110%。未報價、缺少基準、勝場不符或缺少必要指標不能通過。勝場計數一致不能獨立證明沒有誤判，仍須核對結算回放。

工作未完成、版本或費用不明、舊版驗收已通過或計畫結束時停止。已完成且費用可核對的批次，即使超出舊版調用、費用、速度或重播門檻，仍會繼續執行預先列明的下一批。費用上限請在控制台授權中設定。用 `get_job_log` 及 `get_job_screenshot` 找到反覆失敗的操作，保留失敗樣本。可用 `replay_test_frame(job_id, incident_id)` 將已保留的導航截圖交給當前記憶判讀。回放沒有上一個操作的上下文，影像經過 JPEG 壓縮，結果不能代替實機驗收。針對共通原因加入離線回歸測試，再作最小修改。不要以特定活動、座標、截圖或延長等待來調高數據。已用作調整的驗收樣本，下一次改列開發集，另選保留樣本。

代碼修改、測試和部署由開發工作階段負責。測試權杖沒有推送或部署權限。等 CI 與部署完成後，再用新的計畫檔執行。每筆紀錄的 worker_version 是執行中 Worker 的程式與模型檔案摘要，不能直接當作 Git SHA。跨版本報告可用以下命令，失敗的工作也會計入。

```sh
python -m scripts.iteration_report private/trial.progress.json private/next.progress.json
```
