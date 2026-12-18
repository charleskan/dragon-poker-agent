# 網頁版檢查範圍

## Neon Pop 控制台

- 執行 `python manage.py test portal --noinput`，包含 FastAPI 登入、CSRF、角色授權、事件串流、MCP 的握手與五項管理員唯讀工具、權杖撤銷及引繼中斷。CI 在 SQLite 和隔離 PostgreSQL 重跑。
- [MCP 診斷](CONSOLE.md#用紀錄-id-診斷工作)應核對紀錄 ID 與工作 UUID 一致，拒絕跨工作及已過期的截圖。權杖須跨登入保留，每位管理員只可持有一枚。重發、撤銷、帳號停用、管理權限移除或密碼變更後，舊權杖均須失效。
- 模擬登入初期、下載、確認首頁前及未知畫面失敗。核對管理員介面和 MCP 可讀取本次工作的最新可用遊戲畫面，排除其他應用程式、其他工作、密碼及引繼資料。模型收到的畫面仍須遮罩。
- 安裝 Playwright 及 Chromium 後執行 `python -m scripts.check_web`。[瀏覽器驗收](scripts/check_web.cjs)使用獨立的管理員、玩家及只讀成員工作階段。測試由邀請到引繼、核對名牌、選關、推送、停止和即時撤權。另測本機表單及 ADB 預留。可加 `cloud` 或 `local` 只跑其中一組。兩者均使用臨時 SQLite 及合成資料，沒有真機操作。
- 個人帳號測試覆蓋無角色首次新增、持有人隔離、一次提交保存和更新、回覆前重新載入、重送及重複引繼碼、同步前後的卡位顯示、停止再編輯、暫停、恢復及移除。離線 VMOS 測試另驗證裝置重用、換角還原、日租價格、缺貨及餘額不足時排隊、避免重複送單和換機續跑。跨角色實機驗收見 [VMOS 說明](infra/VMOS.md)。
- [刷關畫面](CONSOLE.md#查看刷關畫面)測試涵蓋兩條刷關流程、背景編碼、角色與租約核對、換機、超時及撤權。瀏覽器測試以合成 JPEG 驗證開關、顯示時間、避免重傳及切換帳號清圖。實機畫面的更新次數取決於實際出牌和結算時間。
- [容器驗收](infra/smoke.sh)在內部網絡用啟用 TLS 的 PostgreSQL 及正式映像，驗證登出前後的權限、重新啟動、串流及 MCP。測試不需要供應商帳號。
- 另見[操作指南](CONSOLE.md)。下列紀錄保留舊版 UI 與實機樣本測試的日期和範圍。

## 舊版測試紀錄

2026 年 12 月 14 至 15 日在本機 `dragon-poker-agent` 目錄執行。專案包括 Python、Django、Waitress、SQLite、瀏覽器 JavaScript、macOS 文字辨認與既有 Dockerfile，這個網頁服務實際在 Mac 運行。

## 從 Git 取得的副本

2026 年 12 月 15 日在只含 Git 追蹤檔案的臨時目錄，使用已安裝相依套件的 Python 3.11 執行下列檢查。Django 系統檢查正常，86 項網站測試、134 項核心測試、56 項腳本測試通過。另有 15 項需要本機實機畫面或 Vision 的測試自動略過。角色綁定與重複檢查使用合成圖片。新機測試模擬選單校準，並檢查校準失敗時沒有發出雲端請求。實際開機前仍須具備私有校準資料。

```sh
.venv/bin/python manage.py check
.venv/bin/python manage.py test portal --no-input
.venv/bin/python -m unittest discover -s tests
.venv/bin/python -m unittest scripts.test_prepare scripts.test_phone scripts.test_cloud scripts.test_farm scripts.test_compare_jev scripts.test_dashboard
```

## 新租戶及 Clousd

2026 年 12 月 14 日以既有連線唯讀查詢。原機已關機，快照清單回傳 HTTP 410，符合[官方移除說明](https://clousd.com/docs/errors/)。查詢確認帳戶有餘額，版本清單包含 Android 14，網絡選項包含日本和住宅出口。沒有執行建立、開機、重設、安裝、轉移或增值。

- [雲手機測試](portal/test_provision.py)使用獨立資料庫，封鎖外部 HTTP。涵蓋管理員授權、持有人確認、角色隔離、重複請求、失去回覆、餘額不足、關機、Google Play 商店重開及安裝偵測。四租戶同時啟動取得四個不同模擬裝置，第五項工作在建立前被拒絕。
- [瀏覽器測試](scripts/check_web.cjs)使用本機 Playwright 和臨時服務。預留及成員授權實際寫入測試資料庫，付費請求和商店指令由瀏覽器攔截。核對手機版的費用、明確同意、使用者權限、控制台連結和引繼流程。
- 首次實際建立仍取決於 Clousd 金鑰的建立及新裝置控制權限、當日資源和費率。Google Play 的日版供應、登入與遊戲引繼須由管理員在實機工作階段核實。

## Google Play 設定與權限

2026 年 12 月 15 日測試時沒有申請付費裝置、使用真實 Google 帳密、登入 Google、做遊戲引繼或操作原機。

- 使用 `.venv/bin/python -m scripts.google_play --test-vault` 驗證 Mac 鑰匙圈的新增、讀取、變更與移除。測試使用獨立的隨機識別碼與合成資料，測完刪除測試項目。
- 使用 `.venv/bin/python manage.py test portal.test_play portal.test_provision --no-input` 執行[介面節點測試](portal/test_play.py)和[工作流程測試](portal/test_provision.py)。合成介面包括不符的帳戶、其他程式覆蓋、錯誤登入欄、付款和服務提示、兩步驗證、登入失敗、延遲安裝、遊戲未在前景和取消。測試檢查普通成員看不到手機資料、不能恢復登入或確認引繼，並檢查工作資料和紀錄沒有合成帳密。
- [瀏覽器測試](scripts/check_web.cjs)另以攔截回應模擬開啟 Mac 視窗、安裝進度、管理員驗證和普通成員等候畫面。實際 Android 介面節點如與合成樣本不同，可能需要管理員在 Clousd 完成額外步驟。
- 51 項 Google Play 和新機測試通過，涵蓋 Clousd 客戶端的請求格式、操作限速、過期序號及不重送密碼。網頁測試通過 63 項寬度檢查。本機換版前後的兩個租戶、成員分配和 13 筆工作記錄相同。
- Mac 休眠及背景喚醒期間，Apple Vision 曾等候 Neural Engine 載入模型而逾時。2026 年 12 月 15 日早上重測，同一組合成文字在 1.35 秒及 0.25 秒內辨認完成。開啟 Vision 後，101 項網站測試、134 項核心測試、56 項腳本測試全部通過，涵蓋角色首頁、裝備及活動。另通過四路本機 WebRTC 回放。完整測試使用本機私有樣本。以下指令可在具備樣本的 Mac 上重測，毋須啟動手機。

```sh
.venv/bin/python -m scripts.check_agent_input
DRAPO_TEST_VISION=1 .venv/bin/python manage.py test portal.tests.VisionImports --no-input
```

## 相依套件

專用工具 `osv-scanner`、`trivy`、`pip-audit` 均未安裝。自動掃描無法確認高危或嚴重問題的數量。掃描結果保存在本機 `private/web-scan/report.json` 及 `report.md`。

另按 [PyPI JSON 版本資料](https://docs.pypi.org/api/json/) 查詢虛擬環境的 26 個套件版本。以下為該次回應中附有未撤回通報的套件。有些通報以多個識別碼指向同一問題，沒有重複計算風險。資料只反映查詢時的通報，未核實程式路徑是否受影響。

| 本機套件 | 該次資料中列出的最高修補版本 | 核對連結 |
| --- | --- | --- |
| pip 24.0 | 26.2.0 | [版本資料](https://pypi.org/pypi/pip/24.0/json)及[相關通報](https://osv.dev/vulnerability/GHSA-qwm4-qh6w-59xr) |
| setuptools 65.5.0 | 84.1.0 | [版本資料](https://pypi.org/pypi/setuptools/65.5.0/json)及[相關通報](https://osv.dev/vulnerability/GHSA-xmj3-9gf7-h52w) |

套件原始版本清單和各通報連結保存在 `private/web-scan/versions.json`。上面兩項屬安裝及建置工具。此檢查沒有自動變更它們，也沒有從伺服器提供安裝套件的介面。

## 對外服務前

1. 在隔離環境核對現時支援的建置工具版本和相關修補，重建依賴並執行 `python -m pip check`、[網頁回歸測試](WEB.md#驗證) 和獨立相依套件掃描。
2. 以實際 HTTPS 網域執行 `manage.py check --deploy`。本機 HTTP 模式只供迴圈位址使用。HTTPS 設定會要求安全 Cookie、HTTPS 重新導向及主機 HSTS。未替使用者決定全部子網域和瀏覽器預載政策，Django 仍提示 W005、W021。
3. 驗證反向代理的主機標頭及 TLS、阻擋外部直連後端、邀請連結可達性、錯誤回應、存取權限和備份還原。這次未部署公網，未檢查外部基建或正式服務。
