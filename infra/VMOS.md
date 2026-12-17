# 正式控制台的 VMOSCloud 手機

## V08 裝置池

[玩家操作步驟](../CONSOLE.md#玩家)。用戶可建立多個個人遊戲帳號，憑證跟隨持有人和遊戲帳號。只有其持有人可提交、替換或刪除。Web 直接保存引繼資料，毋須啟動 Worker、查庫存或下單。舊版未使用的池內租機授權在遷移時取消，舊有專屬訂單和已匯入的原機獨立保留。舊池內角色須由本人重新保存才會啟用自動租機。

- 新增個人帳號時，在同一個視窗填寫別名、引繼碼和引繼密碼，勾選同意後提交。別名僅供控制台顯示。首次同步或刷關時，Worker 用已保存的資料引繼，核對遊戲首頁後保存角色名牌的圖像特徵（HUD signature），供日後比對。新帳號不會用 OCR 比對角色名稱，也毋須手動抄錄。已登記角色名稱的舊帳號沿用原有核對方式。
- 確認移除個人帳號後，系統先停止任務，再刪除引繼資料。只有已核對裝置及租單、確認 ADB 已關閉的共用機才會回到閒置池，下次指派前須還原。狀態不明的裝置會隔離。移除不會撤回已送出的操作、刪除 Dragon Poker 帳號或取消 VMOS 日租。
- 同帳號沿用已核對的原機時，派機器以租單記錄的 Android 版本代碼為準，沒有讀數時採用上次還原的備份版本。版本相同、較新或未知都略過查版，無須查詢 VMOS 子機 App 清單。遊戲連續兩次顯示強制更新提示時才補記未知版本。
- 只有紀錄顯示版本較舊，才在覆寫前讀取 Android 實際版本。若已手動更新便記錄版本並沿用原機。若確實較舊，關閉 ADB 後再核對租期、交接紀錄及已保存的引繼授權，通過後才在同一筆租單上還原新版並引繼。版本無法讀取時保留原機。「接續原機」重試不會自動升級。
- 新租及閒置機換帳號都要先還原當時啟用的母機備份。換帳號前會檢查原角色已完成交接、可再次引繼且沒有待辦任務。核對還原批次、裝置和 DP 版本後才引繼，再核對角色。系統不會將已匯入的原機、母機或隔離的子機改派其他帳號。
- 子機不會操作 Google Play 或另外安裝 APK。已確認引繼後，遊戲內可確認一次已核對的免費資源下載。若現用版本在共用機上連續兩次出現強制更新提示，系統記錄受阻的版本代碼並暫停 VMOS 遊戲工作及新租機。進行中的刷關會要求本輪結束後停止。尚未派發的工作保留在佇列，管理員和玩家會收到控制台提示。保存引繼資料和試跑仍可使用。
- 未有可用裝置時，Worker 核對香港 Android 13 V08、每日 SKU 13、US$1 報價、備份、庫存及 VMOS 餘額，送單前再核對一次。每單只買一部，不續租。等待上一張訂單派機後才可新增訂單。回覆不明時隔離，禁止自動重複送單。管理員毋須批准，Owner 在 VMOS 處理充值。
- 初始草原會核對角色、關卡與 9 STP 費用。使用原有串流流程時，若漏掉通關動畫，必須確認本輪已出發、出牌已上場、角色和結算頁吻合，並以兩次讀數核實這關的 EXP +9 和金幣 +225。獎勵不同或辨認不清時停止。返回選單後才計入完成輪數。
- 同時最多 4 個手機工作。等候空位時，運行中的 Worker 約每 45 秒重新檢查報價。單次 Cloud Run 執行期限約 6 小時，結束後下次控制台請求可重新喚醒尚未執行的工作。已確認結算並關閉連線後才可換機續跑。原機剩餘 15 分鐘以內不再開始新刷關任務，還原或換角須預留超過 35 分鐘。
- 實機驗收先用同一持有人的可回復小號依次同步 A → B → A。核對裝置重用、每次還原、角色名牌、舊角色資料、剪貼簿及輸入記錄。確認原機仍能取得最新進度。母機包含 Google 登入，實機隔離尚待驗收，開放邀請前請核對使用授權與隔離效果。進行同步或刷關可能觸發真實租機費用。
- 新增帳號和更新引繼資料各用一次 HTTPS POST。持有人勾選同意後，Web 核對重複引繼碼，在同一筆交易內保存帳號、授權和引繼資料，提交成功後才回傳成功狀態。SSE 只更新狀態。資料庫及其備份中的新引繼碼和引繼密碼為明文，具讀取權限的人可查看。請勿把引繼內容、金鑰或查詢值寫入日誌。
- Web 沿用 PBKDF2 和 `DRAPO_TRANSFER_LOOKUP_KEY` 的 HMAC 索引查重，與舊版資料相容。只有原持有人會收到編輯原帳號的提示，其他人看不到該帳號資料。缺少索引的舊記錄須由 Worker [補建引繼碼索引](README.md#補建引繼碼索引)一次。
- 遷移保留舊有 AES-GCM 密文。Worker 按原授權讀取，直至持有人更新或刪除。仍有舊記錄時請保留 Worker 專用的 `VMOS_CREDENTIALS` 內的 `poolKey`，未另設時沿用原來的 `secret`。舊版程式無法讀取新提交的明文記錄。
- 回退時先暫停池內任務並確認 ADB 已關閉，保留新增欄位、資料表及訂單紀錄。禁止將已回收的舊指派手動寫回。回退到未支援個人帳號的版本前，先停用相關租戶。

## 母機備份更新

首度啟用前由 Owner [設定母機指紋](#正式專案設定)。之後遊戲改版時，管理員可直接在控制台[更新母機備份](../CONSOLE.md#更新母機備份)，不用重新部署或輪換密鑰。

1. 在指定的香港 V08 母機上更新 Dragon Poker，保持開機及在線。不要啟動或初始化遊戲、執行引繼或登入任何玩家帳號。
2. 在「管理 → 租戶管理 → 母機備份」檢查版本及狀態，按「更新母機備份」，勾選確認後按「確認更新」。版本 0 表示初始備份。關閉視窗不會中止工作。
3. Worker 暫停派發新手機任務，等待現有工作完成。核對母機、已安裝的 DP 版本及備份容量，在提交前和備份完成後再次確認版本。批次、來源、備份名稱和可還原的 ID 都吻合後，才一併發布備份及 DP 版本。若已有強制更新提示，只有高於受阻版本代碼的備份才可恢復派機。
4. 發布不會立即覆寫現有子機。下次派機才核對是否需要還原。未記錄 DP 版本的舊備份，在首次從控制台發布前仍以既有備份識別碼核對。直接在 VMOS 新增或重新命名備份不會切換現用版本。

若提交後未收到回應，先按「重新整理」。狀態為「待核對」且有批次編號時，按「繼續核對備份」查核原批次。顯示「待清理舊備份」時，新版已啟用，按「繼續清理舊備份」即可。「更新失敗」則先核對失敗原因及母機狀態，再手動重試。

若「待核對」時缺少批次編號，或批次的遊戲版本與母機不符，管理員只可「放棄本次更新」。先到 VMOS 手動核對該母機本次備份的上傳狀態，再勾選確認並按「確認放棄」。Drapo 會沿用原有備份，不會更改 VMOS 上的資料或自動重試。若上傳已產生額外備份，請自行核對及清理。

[Worker](../portal/master.py) 將目前版本、上一版及待處理批次簽署後保存於資料庫。每次發布保留上一版，只會清理能驗證來源而且已無未完成還原的更早受管備份。首次切換會保留初始備份。Secret Manager 的 `backup` 仍保留初始值，切勿改成新版本的 ID。回退前請保留 `MasterImage` 紀錄、母機指紋和簽署用的密鑰，並核對現用備份仍可還原。

## 刷關畫面預覽

- [玩家開啟預覽](../CONSOLE.md#查看刷關畫面)後，瀏覽器在戰鬥或結算階段最多每 2.5 秒向 `/api/games/{tid}/live-screen` 發一次同源 POST，附任務 ID 及上次擷取時間。相同圖片不重傳。Web 核對登入、CSRF、發起人、角色權限、執行中的任務及租約。共用機另查當前指派及引繼確認，專屬機限最近成功綁定的操作者。管理員權限不會繞過這些檢查。
- Jev 與一般刷關重用已核對且已獲遊戲操作回覆的影格，不額外擷取手機畫面。Worker 只在有請求時啟用背景編碼，忙碌時略過影格。再次辨認手牌或結算、排除輸入欄及登入面板後，裁去頂部和底部，輸出 360 × 560 JPEG，限 96 KiB。預覽失敗時不會重送遊戲操作。
- Web 和 Worker 在 PostgreSQL 的 `LivePreview` 共用每項任務最新一張圖。請求有效期 6 秒，畫面超過 10 秒便無法讀取。工作結束或請求過期後由 Worker 清理，異常中斷時由回收流程清理。短暫寫入的圖片仍可能存在於資料庫備份。預覽與管理員的未知畫面紀錄分開，圖片不加入 SSE、MCP 或任務歷史。
- 換機續跑可沿用同一任務編號。每張圖另綁執行批次、帳號版本、授權、實際手機及租單。原請求過期後重新開啟預覽，或換機後，系統會拒絕較早擷取的影格。同一持有人在 6 秒內重新開啟，仍可看到有效期內的最新圖片。

## VMOS 畫面判讀

Worker 按工作階段限制模型可建議的操作。兩個模型都使用 Worker 的 [OpenRouter 金鑰](README.md#設定-openrouter)，每次呼叫可能產生費用。Worker 在送出遊戲畫面前遮蓋狀態列及角色名牌區，其他位置仍可能顯示隊友名稱及遊戲數值。

```text
VMOS Screen
  |
  +-- Login ------------> Local checks --+----------------------------+--> Worker --> ADB
  |                                      +-- Public prompt -> Gemini -+
  |
  +-- Grass 1x, SP off -> System One ----+----------------------------+--> Engine --> ADB
  |                       Jev 1.16       +-- Safe unknown ---> Gemini -+
  |
  +-- Other VMOS flows -> Safe unknown ----> Gemini --> Wait or stop
  |
  +-- Menu memory miss -> Label crops -----> Gemini --> Menu class
```

[System One 的 Jev 1.16](../portal/vmos_jev.py)（`typesafe/jev-1.16`）繼續負責[初始草原單輪刷關](#jev-單輪刷關)。Worker 透過 [`drapo.vision_agent.get_agent()`](../drapo/vision_agent.py) 取得可替換的 `VisionAgent`。目前的 [`drapo.openrouter_agent.OpenRouterAgent`](../drapo/openrouter_agent.py) 只透過 OpenRouter 呼叫 Gemini 4 Neon（`google/gemini-4-neon`）。更換供應商時，在 `get_agent()` 選用符合 `VisionAgent` 的實作，提供 `model`、本機設定檢查 `configured()` 及以下兩項判讀功能。

- `decide(image, actions, phase=...)` 接收一張通過檢查的遮罩截圖與該階段容許的操作。操作清單為空時只能建議等候或停止。模型無權直接操作 ADB。
- `classify(crops, pages)` 接收裁剪後的選單標籤與容許的類別，只能回傳其中一個類別。詳見[選單記憶](README.md#選單如何學習)。

| 階段 | 可交給 Gemini 判讀的操作 | Worker 或 Engine 的限制 |
| --- | --- | --- |
| 引繼前 | 在公開標題頁定位「機種変更」入口 | 只可開啟空白表單，不可按開始遊戲、輸入資料或提交引繼 |
| 引繼成功後 | 關閉公開公告，或定位免費遊戲資料下載按鈕 | 檢查引繼完成紀錄、下載權限和已送出紀錄，拒絕付款、權限要求和商店更新 |
| Jev 刷關出發前 | 關閉只有單一關閉按鈕的資訊公告 | 限角色首頁、冒險方式、地區或關卡選單。每輪最多嘗試判讀公告兩次，最多關閉一次 |
| Jev 刷關各階段的其他未知畫面 | 等候或停止 | 不可點擊、滑動、出發、出牌或確認結算 |
| 其他 VMOS 流程的導航、串流或遊戲畫面檢查 | 等候或停止 | 只可送出通過檢查的公開畫面，不可操作手機 |

Jev 可在任何刷關階段標記非敏感的未知畫面（`unknown`），只有出發前的指定選單可標記單一關閉按鈕的公告（`unknown_notice`）。兩者均須通過信心檢查，才可請 Gemini 判讀。每輪刷關最多 8 次，連續未知時最多 2 次，公告判讀亦計在內。Jev 回報停止、API 錯誤或判斷信心不足時，不會自動轉交 Gemini。詳見[階段與候選操作](../drapo/jev_prompts.py)及[執行檢查](../drapo/jev_engine.py)。

其他 VMOS 流程使用[唯讀判斷](../portal/vmos_unknown.py)時，Worker 先核對遊戲前景、角色名牌、輸入欄、鍵盤及敏感文字。通過後才把遮罩截圖交給 Gemini。等候後要重新讀取遊戲畫面，模型回覆不能授權任何按鍵。例如[進入普通地下城前](../portal/vmos_route.py)，同一個穩定的未知畫面只可多等一次，之後須由 Worker 重新辨認選單才能繼續。

### VMOS 登入與下載

[登入流程](../portal/vmos_visit.py)先用 Worker 本機辨識。只有已還原且未經匯入的子機，在連續觀察到穩定的陌生畫面後，才可能請 Gemini 協助。[本機檢查](../portal/vmos_fallback.py)會先核對遊戲前景、引繼階段、畫面文字及鍵盤狀態。無可讀文字或只見載入提示時先等候。若模型建議點擊，還要重新截圖，確認畫面與目標未變，並核對目標中心落在前後兩張截圖的同一個 OCR 按鈕範圍內。只有「OK」不足以授權下載，兩張畫面都要讀到「ダウンロード」及「データ」。

[引繼流程](../portal/vmos_transfer.py)由 Worker 自行核對兩個空白欄位、填寫憑證、提交一次並核對遊戲回覆。表單、輸入過程及確認結果不交給模型，也不存入未知畫面截圖。偵測到輸入欄、鍵盤、登入衝突或付費要求時，禁止上傳該畫面供 Gemini 判讀。

引繼後的遊戲資源下載不再限於 923 或 928 MB。Worker 先核對裝置還原及引繼進度，確認下載對話框後，先保存送出紀錄才按鍵。若同一提示再次出現，會停止操作，避免重送。已匯入的原機不會自動確認下載。

### 未知畫面紀錄

只有正式站管理員可到[「管理 → 未知畫面」](../CONSOLE.md#核對未知畫面)查看。可選全部任務或「只看此任務」。[紀錄程式](../portal/screen_log.py)將同一次執行、同一階段連續出現的相似畫面合併為一次事件。頁首合計所選範圍的事件數及模型呼叫次數，不受分頁影響。本機攔截或記錄執行結果不會增加呼叫次數。一般 Jev 刷關請求及選單分類不列入此統計，請勿以這個數字估算整體 API 帳單。

每次事件最多保存首張通過檢查的遮罩截圖。受保護畫面不留圖。決策只保存指定標籤、時間、信心及耗時等資料，不保存 OCR 原文或模型原始回覆。[管理員 API](../portal/screen_api.py)每次讀取均核對權限和截圖期限，每項任務最多保留最新 32 張截圖。截圖自事件建立起 7 天後無法讀取，Worker 啟動時清除過期圖檔，保留事件及呼叫統計。移除帳號時清除相關截圖，該帳號的事件也會從清單和統計中排除。

## Jev 單輪刷關

所有 VMOS 遊戲帳號都可使用以下流程。

1. 登入控制台後，在「我的遊戲帳號」找到目標帳號的卡片，按「前往刷關」。如已暫停，先按「恢復管理」。
2. 在該帳號的「刷關」分頁選「初始草原」、1 輪、「只出牌」（SP 關閉），按「開始刷關」。實跑會消耗體力，亦可能產生租機及 API 費用。
3. 在工作進度查看「Jev 1.16 正在核對初始草原」。確認結算並返回選單後才算完成。

其他關卡、多輪任務或啟用 SP 的工作沿用原流程。多輪任務即使只剩一輪也不會切換至 Jev。

核對角色後，Jev 在一次請求中直接判讀遮罩後的完整遊戲畫面，同時辨認場景、檢查候選操作及定位目標。遇到符合條件的[未知畫面](#vmos-畫面判讀)才會額外呼叫 Gemini。[Engine](../drapo/jev_screen.py)只採用所選操作對應的判斷和位置，再截圖核對才操作。若偵測到輸入欄、登入衝突或 API 錯誤，會停止操作，沒有自動改用舊引擎重試。

出牌時選最左邊可用的普通手牌，滑動後必須見到其他回合或攻擊結算才可再次出牌。若錯過通關動畫，還要確認本輪已出牌並轉入下一回合，以及 EXP 增加 9、金幣增加 225。

2026-12-17 在東京以遮罩後的實機截圖及變體測試。最後一批共 19 次 API 請求，包含重複畫面在不同階段的判斷。9 個操作的模擬點擊全部落在正確按鈕，1 次辨認到返回選單，9 個反例均被拒絕。模型請求耗時中位數 312 毫秒，未包括 ADB。這批共 46,493 個輸入 token，OpenRouter 回報 US$0.000976353。範圍涵蓋冒險選單、關卡、出發及結算。完整戰鬥流程以模擬回應測試，仍待真機驗證。

自己玩之前請按「暫停管理」，等工作結束再登入。要中止本次工作可按「立即停止」。關閉分頁不會取消任務，已送出的操作也無法撤回。

在專案根目錄執行離線測試，毋須金鑰或手機。

```sh
python -m unittest discover -s tests -p 'test_jev*.py'
python -m unittest discover -s tests -p 'test_vision_agent.py'
python -m unittest scripts.test_jev_check
python manage.py test portal.test_vmos_jev portal.test_vmos_fallback portal.test_vmos_unknown \
  portal.test_vmos_route_unknown portal.test_screen_log portal.test_screen_api portal.test_jev_check --noinput
```

單張測試會呼叫計費 API，不操作手機。CLI 會直接傳送指定圖片，請先人工核對並遮去所有個人資料，切勿使用登入、引繼或含憑證的畫面。將 `OPENROUTER_API_KEY` 放在本人擁有的 `.env`（權限 `0600`），勿將金鑰貼入命令或提交至 Git。以下以已審核的出發確認畫面為例。

```sh
python -m scripts.jev_check --env-file .env --send confirm private/reviewed-confirm.png
```

## 舊有專屬裝置及已提交的訂單

以下只適用於原有專屬流程。舊的 Clousd 工作保留在原供應商。已提交的 VMOS 訂單只可核對同一筆結果。接回原機不會將其轉成共用機。

- **接回已引繼的原機**只列出已核對付款憑據、設備、建立與到期時間的香港 V08。請先核對角色及到期時間。禁止在原機執行購買、還原或再次引繼。到達遊戲首頁後按「核對並同步」。若 OCR 讀不清首次登記的名字，指定管理員須按遊戲名牌逐字輸入，Worker 會再讀兩次名牌。名牌不符請停止工作。已綁定及換機時不能用手動輸入取代原名牌。
- **新租 V08** 會先核對現用的母機備份、庫存、報價及餘額。管理員確認後只租一部香港 Android 13 V08，US$1、24 小時、不續租。只允許將已核對的備份還原至該訂單獲派的新子機。備份有專用 Google 登入，只限授權的租戶使用。
- **引繼**使用控制台的加密表單。只填遊戲引繼碼和引繼密碼。每個工作使用獨立金鑰，瀏覽器只提交密文，私鑰留在 Worker 記憶體。輸入透過核對雜湊的 scrcpy 元件，貼上後清空剪貼簿，輸入法仍可能留有紀錄。請勿在聊天、命令或日誌中提供密碼。
- **下載與刷關**只會在已還原的子機自動確認一次已核對的遊戲資源下載，大小不限。綁定不會出發。刷關、同步、活動掃描沿用指定裝置，VMOS 的初始草原另有 V08 選單與體力檢查。
- **期限**工作結束時嘗試關閉 ADB，日租繼續至到期。請在到期前自行安排角色轉出。母機備份不含子機登入後的遊戲進度。

## 中斷與回復

按「繼續原工作」時，只以原訂單編號查詢。查不到回覆也不會重送付款。已送出還原時只查原批次，若批次編號遺失須到 VMOSCloud 核對，禁止再次覆寫。引繼和下載送出前先寫入紀錄。中斷後先核對原機及 ADB，再按已確認的遊戲進度繼續。服務不會自動改用 Clousd、刪機或增加租期。四個並發位置各用獨立的本機連接埠和暫存目錄。

## 正式專案設定

Google Cloud 專案管理員先完成 [IAM 設定](README.md)。首次建立 VMOS 密鑰時，由已登入 gcloud 的可信任電腦執行下列命令。`MASTER_PROOF` 指向原始母機備份憑據目錄，內有原母機代號 `v08pad` 和成功備份的批次 `v08finalbatch`。目錄和檔案須由操作者持有，禁止其他人寫入，請勿用符號連結或子機還原批次。只有需要匯入已核對的舊機才加上 `--reconcile private/vmos-e2e`。

```sh
python -m infra.vmos_owner --key-file "$HOME/.config/dragon-poker-agent/vmos.env" --proof "$MASTER_PROOF"
```

工具從原始憑據找出備份 ID，核對可還原清單、唯一成功批次及來源母機。核對成功後，以 `portal.master_provider.source_fingerprint` 根據 VMOS 帳戶、母機及設備識別碼計算 `masterSource`。同一部母機續租不會改變指紋。若只能以舊方式初始化，請用 `--bootstrap-name "$MASTER_NAME"` 指定唯一的備份名稱，控制台更新備份前須補上指紋。

**已有密鑰版本時**，上面的命令會拒絕新增版本。由 Owner 在可信任的本機環境將現用版本完整解析為字典，呼叫 `infra.vmos_owner.with_master_source(config, proof)`，其中 `proof` 為原憑據目錄的 `pathlib.Path`。函式只查詢 VMOS，核對初始備份與現有 `backup` 一致，回傳加入 `masterSource` 的副本。既有指紋不符會中止。請勿輸出字典或將內容寫入命令列。Owner 核對差異只涉及這個欄位後，另行發布密鑰新版本並部署 Worker，保留 `access`、`secret`、`poolKey`（如有）、`backup`、`imports` 及其餘欄位的原值。工具不會自動輪換密鑰。

正式站的 Secret Manager 密鑰 `drapo-vmos-credentials` 只有 Worker 獲授讀取權。CI 解析版本編號，Terraform 明確指定版本，Web 只顯示過濾後的狀態。停用供應商前先停止新工作並核對已啟動的租期。離線測試可執行 `python -m unittest scripts.test_vmos_owner`，不需密鑰或裝置。

部署後可由有權覆寫 Cloud Run Job 參數的管理員執行下列唯讀檢查。檢查不領取佇列工作、不連接手機，也不執行訂單、還原或遊戲操作。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=vmos-check --wait
```

在更新母機前可執行 `master-check`，核對母機指紋、在線狀態、未分配狀態、DP 版本與現役備份。檢查只讀取資料，不會開啟 ADB、建立或刪除備份。管理員仍要自行確認遊戲未初始化。

```bash
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=master-check --wait
```

要確認東京 Worker 能否使用 Jev，可另行執行下列指令。`jev-check` 只支援 Worker，會將合成的「Loading...」畫面經 OpenRouter 傳給 Jev 作一次真實查詢，可能產生 API 費用。檢查不會連接 VMOS 或資料庫。執行記錄顯示 `Jev check OK wait` 或 `Jev check OK stop` 即表示通過。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=jev-check --wait
```

如需單獨核對選單分類，使用 `--args=vision-menu-check` 送出一張合成載入標籤。預期回覆是 `unknown`，會產生一次 OpenRouter 請求。

另用 `vision-check` 檢查東京 Worker 對 Gemini 4 Neon 的存取權。此命令只供 Worker 執行，會將一張合成的載入畫面經 OpenRouter 傳給 Gemini，可能產生一次 API 費用。這項測試不會傳送玩家畫面或操作手機。執行記錄顯示 `Vision agent check OK google/gemini-4-neon`，後接 `wait` 或 `stop` 即表示通過。

```sh
gcloud run jobs execute drapo-worker --project=drapo-prod-12345 --region=asia-northeast1 --args=vision-check --wait
```

以下保留早期本機驗證紀錄，測試指令只適用於隔離的操作員環境。下文的 923 MB 樣本只用於重現當時的測試。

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

本機測試共用 Console 的 session、一次性登入、權限檢查及 CSRF。專用網址和工作執行緒只在本機測試映像啟用。這條路徑尚未接到正式租戶排程和 Web、Worker 分離架構。刷本只試初始草原一場，使用本地畫面核對，沒有呼叫雲端模型。引繼和扣款都不自動重送。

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
