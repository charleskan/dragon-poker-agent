# Dragon Poker 日版 PvE 助手

[開啟控制台](https://drapo-web-481892049079.asia-northeast1.run.app/) · [玩家操作](CONSOLE.md#玩家) · [管理員指南](CONSOLE.md#管理員) · [MCP 唯讀查詢](CONSOLE.md#mcp-唯讀查詢)

玩家在控制台完成引繼後即可[掃描活動](CONSOLE.md#掃描活動)、選關及刷關。掃描顯示「部分完成」時，已核對的難度仍可使用。需要協助時，打開「紀錄」裡的該次工作，複製「紀錄 ID」交給管理員。

管理員可設定成員權限，或透過 MCP [用紀錄 ID 診斷工作](CONSOLE.md#用紀錄-id-診斷工作)。舊版短期權杖須重新發行。

要用私人 Console、共用 Cloud Run Worker 和 Neon，請跟 [Drapo 雲端設定](infra/README.md)。VMOS 可共用已核實的遊戲操作。主卡組和 SP 選擇按角色分開，不需要上載 Mac 的私人範本。

## 從 Git 取得專案

在裝有 Python 3.11 的 Mac 上，進入儲存庫目錄後可先離線驗證出牌。網頁版和 Mac 文字辨認另需 Xcode Command Line Tools。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements-web.txt
.venv/bin/python -m drapo plan '5 6 8' '3 7 10 K'
.venv/bin/python manage.py check
```

可在沒有雲手機和帳密的環境執行[離線測試](WEB-CHECKS.md#從-git-取得的副本)。

Git 保存程式、資料庫結構、兩個辨認模型和操作說明。`private/`、實機截圖、錄影、遊戲安裝檔、金鑰、租戶資料庫和 Mac 編譯產物都只留在本機。文件中指向 `private/` 的連結是原機驗證記錄。全新下載可以執行離線牌型測試。若要接續原有租戶和選單辨認，須另外從受信任的備份還原對應的私有資料。Google Play 帳戶要在執行服務的 Mac 上設定，詳見[新機設定](WEB.md#新租戶自動建立-clousd-手機)。

## 已驗證環境

日版 4.13.0 已在 Clousd 的 Android 14 雲手機 **Dragon Poker - PvE 01** 安裝並完成 Google Play 確認。新測試角色 **Sora** 選了火屬性「魔女っ子フラメ」，已通過教學及普通關卡。重開機後角色和資料仍在。沒有引繼、綁定或重置舊帳號。

遊戲在雲手機執行。控制端在 Mac 用 Python 3.11、OpenCV 及牌型評分，一般回合由本機處理。網頁管理員可選用 Recovery Agent 處理卡住的選單或讀不清的回合，並[回看及匯出決策](WEB.md#recovery-agent-與決策紀錄)。已測試一部真實雲手機及四路模擬串流。Linux 容器已在本機測試，未另租控制端伺服器。詳見[實測紀錄](RESULTS.md)和[雲端部署說明](CLOUD.md)。

## 網頁版與多租戶

雙擊 [Web.command](Web.command) 啟動本機網站，或在服務運作時開啟 [Drapo](http://127.0.0.1:8731/)。第一次請在 Mac 上使用啟動器，並設定管理員密碼。網頁版可切換租戶、查看 STP 和龍石、檢視主卡組及 SP、選關、試跑、啟動和停止工作。成員可以分別授予檢視或操作權限。

詳見[網頁版使用說明](WEB.md)。關閉分頁後工作會繼續。需要停止整個網頁服務時使用 [StopWeb.command](StopWeb.command)。瀏覽、試跑及匯入截圖不會開機。

網頁版支援在遊戲內引繼及跨裝置換機。引繼完成會同步角色、裝備與可見的限時活動，往後也可「只掃描活動」。活動清單按角色分開，未核對的特殊入口會標示待確認。管理員可在「租戶管理」選 Clousd 或已登記的自管 Android，並按用量試算成本。詳見[時間視窗、本機出牌、Codex 復原與裝置接入](RUNTIME.md)及[W 合體與 SP 策略](PVE.md)。

登入[正式控制台](CONSOLE.md)後會開啟「我的遊戲帳號」。新增時在同一個視窗填寫別名、引繼碼及引繼密碼，勾選同意後透過 HTTPS 一次提交，資料庫以明文保存遊戲引繼資料。按帳號卡片的「前往刷關」，即可切換該帳號的「刷關」、「卡組」和「紀錄」分頁。首次同步或刷關時會自動引繼並綁定角色。系統優先沿用可用裝置，沒有合適位置時可從 VMOS 餘額自動租用[香港 V08](infra/VMOS.md)，每部 US$1、24 小時、不續租。

正式站的 [VMOS 遊戲選單](infra/VMOS.md#vmos-畫面判讀)由 Jev 1.16 判斷下一步及定位按鈕，涵蓋卡組和 SP 同步、活動掃描、選關、出發及結算。Worker 負責核對角色和消耗、讀取數據及執行操作。限時出牌仍在 Worker 本機完成。

本機 Clousd 流程由管理員先在「租戶管理 → Google Play」或 [GooglePlay.command](GooglePlay.command) 設定一個遊戲專用的 Google 帳戶。新增租戶時選「Clousd · 自動建立新手機」，指定持有人後可預留新機。持有人在 Drapo 確認後才會動用共用餘額。新機會嘗試自動登入 Google Play、安裝及啟動日版遊戲，額外驗證及遊戲引繼由管理員處理。普通用戶只使用 Drapo。詳見[新手機操作步驟](WEB.md#新租戶自動建立-clousd-手機)。

## Mac 選關與刷關

雙擊 [Drapo.app](Drapo.app) 打開控制台。開啟視窗、選擇關卡和「離線試跑」都不會開機。先選「普通地下城」或「限時活動」，設定關卡、難度、輪數和 SP 技能。「開始刷關」會列出總體力上限，按「確認開機」才會使用現有 Clousd 餘額。

普通關可選初始草原及紅、藍、綠三關。活動選單有本期「必殺シャンプー」初級和上級，亦可從四張遊戲截圖匯入相同版面的日版限時活動。詳見[控制台操作、支援範圍和實測結果](DESKTOP.md)。

## 終端機一鍵刷初始草原

開啟 [Farm.command](Farm.command) 即會使用現有 Clousd 餘額開機、啟動遊戲及進入「みんなと冒険開始」。目標為普通地下城 → 旅立ちエリア → 冒険をはじマローン！ → はじまりの草原。每輪三場，最多消耗 9 點遊戲體力。預設一輪，回到選單後會嘗試關機，再核對裝置狀態。想連跑兩輪可在專案目錄執行以下指令。

```sh
./Farm.command 2
```

預設允許 Sora 在全 CPU 戰鬥選用「スキル絶対発動」。若想只出牌，可用 `./Farm.command 1 --sp off`。加上 `--sp both` 亦會考慮「手札シャッフル3」。每次選技都會核對目標日文名稱和按鈕狀態。詳見[選牌與用技條件](PVE.md)。

- 保持 Mac 連線及終端機開啟。要中途停止可按 Ctrl+C，等候關機確認。只有原本關機的指定測試機會被接管。
- 啟動後會核對左上方的角色名字和三個首頁按鈕。未核對前只會處理開始畫面和已知的登入錯誤。若遊戲直接回到戰鬥，不會替未知角色出牌。名字只是一項視覺核對，同名角色未必能區分。
- 冷啟動會先檢查網絡，打開遊戲後等 75 秒才開始看畫面。登入時遇到已知通訊錯誤，最多重試兩次。未知畫面不點擊，連續 100 秒無操作會結束。另有每輪 360 秒加整體 120 秒的串流時限，開關機另計。不要讓兩個控制程式同時接管手機。
- 終端機顯示出牌選擇、已確認手數和操作回覆中位數。詳細紀錄存放在 `private/runs`。每次執行自建一個 JSONL 檔，包含時間和已辨識的牌面。Mac 的單機入口不儲存截圖、聲音、隊友名單、裝置代號或金鑰。
- 會辨認升級後的體力回滿通知、獎勵卡片動畫和隊友名單。只在對應頁面按關閉或下一步，不會申請好友、發言、購物、補體力、增值或自動物色新關卡。
- 強制結束或斷網可能令關機失敗。如未收到「已核對關機」，在 [Clousd 裝置頁](https://clousd.com/app/devices.php) 查看狀態。若角色更換、出現更新、公告或其他未學習的新畫面，可用下面的手動入口。

## 手動打開手機

1. 開啟 [OpenPhone.command](OpenPhone.command)。會先查詢餘額和裝置狀態。按 Return 後開機，開始使用[按量分鐘及流量](https://clousd.com/pricing/)。若已決定直接開啟日版商店頁面，可執行 `./OpenPhone.command --play-now`。這條指令會立即開機並使用餘額，毋須再按 Return。
2. 瀏覽器會開啟 [Clousd 控制台](https://clousd.com/app/devices.php)。選擇 **Dragon Poker - PvE 01**。首部手機已完成 Google Play 驗證。若日後要重新登入，請在雲手機畫面操作。登入入口不截圖、不讀取畫面內容。請勿將密碼、驗證碼或引繼碼輸入終端機或對話。
3. 可在終端機輸入 `p` 再按 Return 開商店頁，或輸入 `g` 再按 Return 重開遊戲。

   商店頁出現「プレイ」代表已安裝。若開啟後顯示「このゲームを Play から入手」，請按「ゲームを入手」，回到商店後選「Play から更新」。遇到「アカウントを確認」時由本人按「次へ」完成 Google 驗證。「アンインストール」會卸載遊戲。

   若 Google Play 顯示「しばらくしてから再試行します」並提到語言，代表商店稍後會重試語言更新。可按 OK，然後用 `p` 確認[日版商店頁](https://play.google.com/store/apps/details?id=jp.co.asobism.drapoker)顯示的按鈕。

4. 完成後在終端機直接按 Return，等候「已核對關機」。手動操作最長 10 分鐘，之後程式會嘗試關機。操作期間保留視窗，避免 Mac 睡眠。若是從其他途徑開機，須自行從控制台關機。

## 其他入口

- [Preview.command](Preview.command) 離線示範場上 5、6、8，手上 3、7、10、K 的決策，也可拖入直向截圖或影片。
- [Connect.command](Connect.command) 建立或更新 Clousd 連線。現有連線可沿用。若須重新連接，請在 [Clousd](https://clousd.com/login/) 的 Settings → Connections → API keys 建立範圍受限的金鑰，貼入本機終端機的隱藏欄位。程式會查詢裝置清單，成功後將金鑰存為 private/clousd.key。這是權限 600 的本機明文檔，請勿分享或上傳。也可使用 CLOUSD_API_KEY 環境變數。

## 日版安裝包

[ADB](https://developer.android.com/tools/adb) 是 Android Debug Bridge，電腦可透過它向手機傳送安裝或操作指令。先前遠端 ADB 等待裝置就緒 22 秒後超時，當時尚未送出安裝指令。實際成功的雲端安裝全程使用 [Clousd App 庫與畫面操作](https://clousd.com/docs/openapi-v1.yaml)，毋須開啟 ADB。遊戲啟動後的 [Google Play 授權](https://support.google.com/googleplay/android-developer/answer/10183279) 是另一個步驟。

[Google Play 套件](https://play.google.com/store/apps/details?id=jp.co.asobism.drapoker) 為 jp.co.asobism.drapoker。本機取得的是 [APKPure 第三方鏡像](https://apkpure.net/jp/ドラゴンポーカー/jp.co.asobism.drapoker/download) 的 4.13.0（224），由主 APK 及 config.arm64_v8a.apk 組成。兩個組件已用 Android SDK 的 [apksigner](https://developer.android.com/tools/apksigner) 驗證簽章及來源戳記。安裝包存放在 private/package，不含在 Docker 建置或雲端部署內容中。

[Clousd 的 App 庫](https://clousd.com/docs/openapi-v1.yaml) 可以安裝單一 APK。日版 4.13.0 的主 APK 要求 ARM64 組件，不能單獨使用。這次的做法如下。

1. 在這部 Mac 以 `.venv/bin/python -m scripts.prepare_phone` 離線核對檔案。再以 `.venv/bin/python -m scripts.build_installer` 建立自用的 Drapo Local Installer。這個工具只支援已核對的兩個原始 APK，本身由本機一次性金鑰簽署，遊戲並無修改或重新簽署。檔案只存放在 private/installer，不能當作官方安裝檔分享。
2. 經私人 App 庫在測試手機上安裝該工具。開啟後只允許此工具作安裝來源，按「安裝兩個已驗證的 APK」。工具會逐一核對 SHA-256，使用 Android [PackageInstaller](https://developer.android.com/reference/android/content/pm/PackageInstaller) 同時提交，由系統確認安裝「ドラポ」。沒有網絡或儲存空間存取權限。
3. 確認「已驗證安裝 4.13.0 · 兩個組件齊全」後撤回安裝權限。這次已移除雲手機及私人 App 庫的臨時工具，保留遊戲。核對畫面見 [本機安裝記錄](private/installer/verified-cloud.jpg)。首部手機已完成這些步驟，登入時不用再跑安裝流程。

scripts/prepare_phone.py 的 --apply 和 --native 為舊的 ADB 測試路徑，會啟動手機和暫時開啟 ADB，亦會在啟動測試時儲存畫面。已安裝遊戲的手機毋須使用。scripts/probe.py 是首部裝置的建立工具，設定好後不用重跑。

## 能力與限制

程式按畫面寬度及 Drag 提示的位置，重新定位四張手牌及場上的牌。連續兩幀的點數、可選牌位和位置一致後，串流模式會核對遊戲仍在前景，再用更新一幀確認決策。教學遮罩中的暗牌只供辨認，不能選取。無法判讀、提示過期、對話遮擋、手牌重複或前景改變時會跳過或停止。

每次滑動或點擊都附上 Clousd 的觀察序號。若其他控制端先操作、序號失效或結果不明，程式會停止，不會重送。出牌後要連續兩幀沒有提示才重新啟用。收到指令回覆後會檢查所選牌格是否已空，其餘三張是否仍在，以及場上同點數牌是否按預期增加。紀錄中的 `seen_on_field` 表示看到這些畫面證據。未確認的手牌不會自動重出。

牌型參考[攻略 Wiki](https://wikiwiki.jp/dragonpoker/ポーカー役一覧)，隊友傾向參考[玩家對 CPU 的觀察](https://wikiwiki.jp/dragonpoker/CPUの挙動について)。啟動時用動態規劃預先計算每種手牌選擇及後續牌點，依選定的隊友模型快取 30,940 個狀態，同一程序內四部裝置共享。這是按估計的隊友傾向計算所有可能點數，沒有逐手隨機抽樣。預設混合隊伍，可加 --team cpu 或 --team human。score 是自訂比較分數，straight 和 participation 是模型估算，confidence 是圖像相似度。這些數字均未用實戰校準。

草原模式會從出牌前兩張畫面核對手牌技能和 CPU 標記。四位隊友都顯示 CPU 時，程式會採用 CPU 估值。能完成順子時優先接順，同樣可入役時會考慮有用的技能。牌面未知時不假設技能種類。判斷不依賴遠端 VLM 或 Jev。詳見[玩法、SP 與離線模型比較](PVE.md)。

`Farm.command` 和原本的雲端部署包使用普通草原路線。Mac 控制台另有選關、活動和難度設定。選單的標題、主要按鈕、部分輔助文字和角色名稱會一起核對。首頁辨識避開三個大按鈕上方的活動貼紙。遮擋、背景變暗或多重匹配時會跳過。遊戲更新後，若文字本身也改了，仍需以新畫面重新校準。未處理同花、完整屬性相剋、狀態異常及特殊 Boss 機制。

`Farm.command` 執行時會暫時防止 Mac 閒置休眠，接駁電源期間也會要求系統保持喚醒。開機和串流模式會比對單調時鐘和系統時間。若休眠或校時令兩者偏差超過四秒，會在下一次檢查時停止輸入。由程式按量啟動的手機會走關機程序。開機請求若逾時，不會重送。清理時遇到手機仍在啟動，會等候轉態再核對裝置詳情和清單。Mac 在完全休眠、斷電或斷網時無法控制遠端電源，請以 Clousd 裝置清單為準。

## 即時串流測量

同一部雲手機，1080×2400，日版 4.13.0 標題畫面。這是香港 Mac 連線當時的結果，樣本較少。

| 測量 | 數量 | 中位數 |
|---|---:|---:|
| /observe 720 像素寬，請求至解碼 | 8 次 | 3,103 毫秒 |
| /observe 360 像素寬，請求至解碼 | 5 次 | 2,755 毫秒 |
| WebRTC 接收端連續兩幀的時間間隔 | 49 個間隔 | 37.4 毫秒 |
| WebRTC 影格轉換及標題頁辨識 | 50 幀 | 3.6 毫秒 |
| app_info 前景核對請求 | 5 次 | 674 毫秒 |

串流第一幀約需 4.15 秒，連線後到幀間隔的第 95 百分位數為 109.3 毫秒。到幀間隔只代表更新頻率。日誌的 `total_ms` 從第二幀一致起計，包含前景核對、再次辨認及送出後等待 API 回覆的時間。後續的 `after_ack_ms` 為回覆至首次觀測到牌已上場的時間，可能包含動畫及其他隊友的操作。

`--stream` 使用 [Clousd ICE 及 WebRTC](https://clousd.com/docs/openapi-v1.yaml) 和 [aiortc](https://aiortc.readthedocs.io/en/latest/api.html)。啟動時取得一次手機尺寸和控制序號，再以最新解碼影格作辨識。遇到串流中斷會嘗試重連，保留原先輪數和時限。前景、位置或新畫面不一致會取消未送出的操作。已實測日版 CPU 及有其他玩家中途加入的 PvE 戰鬥。

## 操作

以下指令在此專案資料夾執行。Mac 的 .venv 已建好。其他機器可使用 Python 3.11 建立虛擬環境及安裝 requirements-stream.txt。只需要離線牌型和截圖測試時可用 requirements.txt。

```sh
.venv/bin/python -m drapo plan '5 6 8' '3 7 10 K'
.venv/bin/python -m drapo replay '/path/to/battle.mp4'
.venv/bin/python -m drapo devices
.venv/bin/python -m drapo run --stream --phone PHONE_NAME --seconds 120
.venv/bin/python -m drapo run --adb SERIAL --seconds 120
```

底層指令預設只觀察已運行、已進入遊戲的手機，結束後保持原有電源狀態。可在 --phone 後以空格列出最多四台裝置名稱。Clousd 使用 [observe 及 act](https://clousd.com/docs/observe-act/) 提取新畫面及控制手機，毋須開放 ADB 網絡連線。另支援已連線的 adb 裝置。預設 100 秒未見可辨識動作即退出。

- --execute 才會發出拖牌及已學習的按鈕動作。第一次實機測試可用 --limit 1 限制一次。--launch 可同時開啟已安裝的遊戲。
- --manage 會啟動原本已停止的 Clousd 手機，**即使只觀察也會使用計費分鐘**。退出時嘗試關機及核對狀態。強制終止、網絡中斷或雲端中止可能令手機繼續計費，請在控制台確認。Clousd 流程不會增值、購買或刪除手機。
- 可用 Ctrl+C 結束。每部手機只能交給一個控制程式管理。

若要教選單，從無敏感資料的截圖中分別框出獨特頁面標題及目標按鈕。兩組參數都是原圖像素的左、上、寬、高。下面是示意數字，正式使用前要按實圖標記。不要教通用確認鍵或涉及消費的按鈕。

```sh
.venv/bin/python -m drapo teach screen.png replay --heading 100 50 200 40 --button 200 700 220 60
```

## 部署及驗證

本機測試使用 `.venv/bin/python -m unittest discover -s tests`。Linux amd64 容器已在本機建置，預設只跑一手離線示例。容器不包含金鑰、原圖、錄影、APK 或 private 資料夾。本機的 private/pve 只適用於已測試的介面，含 Sora 的主頁名稱比對。要校準新角色，需用該角色的遊戲截圖建立獨立範本，勿把舊帳號移到測試手機。

### 登記其他測試手機

每部手機需有獨立的測試角色、不同的可辨識名字，已完成日版教學和下載。只在確定是該測試角色時，用同樣 20:9 直向佈局的遊戲首頁原圖校準。寬度至少 540 像素，畫面不可有瀏覽器框線、鍵盤或彈窗。請勿使用舊帳號畫面。用 Clousd 裝置名稱替換 `PHONE_2`，不要填遊戲暱稱。

```sh
.venv/bin/python -m scripts.stage_route --phone PHONE_2 --home '/path/to/game-home.png'
```

只在本機檢查三個已知首頁按鈕和新名稱，保留名稱局部特徵並沿用其餘頁面範本。不會開機、連線、複製帳號、上傳圖片或覆蓋已登記的裝置。若頁面佈局不同，應用該機畫面重新校準。單機 `Farm.command` 始終只用首部測試手機。

### 舊版單獨執行的雲端 Job

以下為早期已校準的手機部署流程。使用 [GitHub Actions + Terraform](infra/README.md) 的專案可略過這節。

已製作[單部測試機的私人部署包](private/dragon-poker-cloud-v2.tar.gz)，可在 [Google Cloud Shell 按說明部署](CLOUD.md)。壓縮檔包含裝置代號及已校準的識別特徵，請保持私有。未包含 API key。若要替已登記的多機組合重新打包，可在 Mac 執行以下指令，輸出到新的檔案。

```sh
.venv/bin/python -m scripts.pack_cloud --phone PHONE_1 PHONE_2 PHONE_3 --out private/group.tar.gz
```

[東京 Cloud Run Jobs 部署腳本](scripts/cloud-job.sh)已用模擬的 gcloud 驗證參數。尚未部署。需要已有權限的 Google Cloud 專案、已登入的 gcloud、服務帳戶、Secret Manager 中的 `clousd-api-key`，以及專用的私人 Cloud Storage bucket。費用與 Clousd 分開。沒有使用其他雲端帳戶的憑證。若直接從原始碼部署，流程如下。

1. `.venv/bin/python -m scripts.stage_route` 已為本機建立 `private/profiles/<裝置名稱>`。它只輸出 11 個經驗證的特徵檔。每部手機一個目錄。部署時只可將這些目錄放在專用 bucket 的根目錄，保持私有，服務帳戶只需讀取範本。**不要上傳整個 private 資料夾**。
2. 設定 `GCP_PROJECT`、`RUN_AS` 及 `DRAPO_ROUTE_BUCKET`。腳本會掛載[唯讀的 Cloud Storage 磁碟區](https://docs.cloud.google.com/run/docs/configuring/jobs/cloud-storage-volume-mounts)，由 [Secret Manager](https://docs.cloud.google.com/run/docs/configuring/jobs/secrets) 提供 API key。只傳入已建好且獨立校準的手機名稱，一至四部。會在啟動手機前驗證全部範本。
3. 以下為有權限時的操作。第一行部署 [Cloud Run Job](https://docs.cloud.google.com/sdk/gcloud/reference/run/jobs/deploy)，第二行手動執行。無自動排程，平台重試次數為零。未加 `--grassland` 的部署指令只會建立觀察任務。

```sh
DRAPO_RUNS=2 ./scripts/cloud-job.sh --grassland PHONE_NAME
gcloud run jobs execute drapo-grassland --project="$GCP_PROJECT" --region=asia-northeast1 --wait
```

已驗證的本機入口是 `Farm.command`。雲端部署需另測網絡、WebRTC 和實際關機情況。若要直接使用多手機模式，請確保所有裝置都已完成 Google Play 驗證與新手教學、備有各自的遊戲畫面範本，並在啟動前核對裝置名稱。以下指令會開機並消耗餘額。

```sh
.venv/bin/python -m drapo run --phone PHONE_1 PHONE_2 PHONE_3 --stream --manage --launch \
  --execute --grassland --route 'private/profiles/{phone}' --runs 1 --seconds 480
```

### 測試資料

[玩家戰鬥畫面](https://ameblo.jp/miyabon100/entry-11541938455.html)、[NeoGAF 討論串](https://www.neogaf.com/threads/%C2%B4-b-dragon-poker-thread-of-royal-straight-flush-ios-android-jp-d-%C2%B4.805374/)、[gamebiz 示範圖](https://gamebiz.jp/news/380378) 用於取樣及調校。model/pve.npz 只存放降採樣後的識別特徵。scripts/fit.py、check_samples.py、check_sessions.py 可以用暫存參考圖目錄重跑，這些圖未隨專案配送。

下列測試涵蓋核心邏輯、安裝、手動操作、部署、選關、刷關及 Jev 介面，均不會啟動雲手機。重播使用本機私人樣本和紀錄，不含在部署包中。控制台與本機文字辨認另有[Mac 離線檢查](DESKTOP.md#mac-離線檢查)。

```sh
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -m unittest scripts.test_prepare scripts.test_phone scripts.test_cloud scripts.test_farm scripts.test_compare_jev scripts.test_dashboard
.venv/bin/python -m scripts.check_skills
.venv/bin/python -m scripts.check_sp_turns
.venv/bin/python -m scripts.check_grassland
.venv/bin/python -m scripts.check_session_samples
.venv/bin/python -m scripts.check_battles fieldA fieldB
.venv/bin/python -m scripts.check_run private/session/warmFlow.jsonl private/runs/20261213-094919-211141.jsonl private/session/linuxArm.jsonl private/sp/runH/actions.jsonl
```

選單測試涵蓋 222 組標題、按鈕、壓縮及背景變暗的情況。519 幀教學樣本中有 110 幀能辨認，409 幀跳過。另保留六手早期實戰出牌前後的局部特徵。三張參考畫面的 54 種縮放和 JPEG 壓縮變化均符合預期。模擬 20:9 手機畫面的 27 個可出牌變體及 27 個應跳過變體都通過。部分樣本來自同一手或曾用於調校，無法推算所有遊戲畫面的準確率。

若暫存參考圖仍在，可執行 `.venv/bin/python -m scripts.check_video /private/tmp` 及 `.venv/bin/python -m scripts.check_four_streams /private/tmp`。需要允許本機 WebRTC 連線。四路同時連線、每路模擬前景核對 675 毫秒後，這次均選出預期牌位。由確認畫面到模擬操作為 728 至 900 毫秒，未包含真實輸入傳送及伺服器處理時間。
