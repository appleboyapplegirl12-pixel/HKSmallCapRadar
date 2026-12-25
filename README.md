# 🎯 HKSmallCapRadar — 港股細價股莊家異動雷達

自動化每日港股收市後四層篩選工具：先以量價異動（市值、低位橫行收斂、相對放量啟動）鎖定潛在細價股，再串聯**港交所披露易（HKEXnews）CCASS 中央結算系統籌碼**、**近 24 個月合股／供股財技公告過濾**與**近 30 日大股東／董事權益披露（SDI）監控**，最後按訊號優先級排序並透過 Telegram 自動推送觀察報告，配合 GitHub Actions 每日定時運行。

---

## 📁 專案結構

```text
HKSmallCapRadar/
├── config.py                                # 四層篩選門檻、財技/SDI 參數、標籤條件與環境變數
├── market_screener.py                       # 第一層：akshare + 新浪活躍股 + yfinance 量價異動初篩
├── ccass_scraper.py                         # 第二層：港交所 CCASS 籌碼爬蟲（requests + Playwright 回退）
├── hkex_announcements.py                    # 第三層 A：近 24 個月合股/供股公告抓取、60 日去重與財技分類
├── hkex_sdi.py                              # 第三層 B：近 30 日大股東/董事權益披露（SDI）增減持監控
├── chart_analyzer.py                        # 第四層：箱體橫行突破／一陽穿三線偵測與深色 K 線圖繪製
├── telegram_notifier.py                     # Telegram HTML 報告與 sendPhoto K 線圖推送
├── dashboard_exporter.py                    # 輸出 docs/data/latest.json 與 60 日 history.json
├── main.py                                  # 主程式入口、五階段流水線整合、優先級排序與 CLI 參數
├── docs/
│   ├── index.html                           # 手機優先深色金融 Dashboard（GitHub Pages 直接部署）
│   ├── charts/                              # 最新一輪入圍股 60 日深色 K 線突破圖（自動清理舊圖）
│   └── data/
│       ├── latest.json                      # 最新掃描結果
│       └── history.json                     # 最近 60 個交易日歷史紀錄
├── watchlist_fallback.txt                   # 當行情接口失效時的本地備用細價股名單
├── requirements.txt                         # Python 依賴套件
├── .github/workflows/hk_smallcap_radar.yml  # GitHub Actions 每日定時排程（香港時間 20:30）
└── README.md
```

---

## ⚙️ 四層篩選與評分架構

### 第一層：量價異動初篩 (`market_screener.py`)
1. 優先透過 `akshare` (`stock_hk_spot_em`) 獲取全港股最新行情（若東方財富接口限流，自動切換按成交額降序的新浪活躍港股接口；再異常時回退至本地 `watchlist_fallback.txt` + `yfinance`）：
   - **總市值**：`1億` 至 `15億` 港元
   - **最新股價**：`0.10` 至 `3.00` 港元
   - **當日成交額**：`>= 200萬` 港元
   - **當日升跌幅**：`+1.0%` 至 `+12.0%`（捕捉溫和啟動）
2. 透過 `yfinance` 批量拉取過去 3 個月日線，以前 20 個交易日為基準計算：
   - **相對成交量 (`RVOL`)**：今日成交量 / 過去 20 日平均成交量 `>= 3.0`
   - **20 日橫行波幅 (`20D_Range%`)**：`(20日最高價 - 20日最低價) / 20日最低價 * 100 < 25%`
3. 按 `RVOL` 由高至低排序，最多取前 **15 隻**進入後續籌碼與財技分析。

### 第二層：港交所 CCASS 籌碼過濾 (`ccass_scraper.py`)
- 目標網址：`https://www3.hkexnews.hk/sdw/search/searchsdw_c.aspx`
- 使用 `requests.Session()` 先 `GET` 提取 `__VIEWSTATE` 等隱藏欄位再 `POST` 查詢（失敗自動回退 Playwright headless Chromium），每次請求延遲 `1.5–3.0` 秒。
- 自動跳過週末及無數據假期（最多回溯 10 日），對比**最新交易日**與**5 個交易日前**數據，計算 `top5_pct`、`top10_pct`、`top5_delta_5d`、`ccass_total_pct`、`ccass_total_delta_5d` 及 `top_buyer_broker`。

### 第三層 A：合股／供股財技公告過濾 (`hkex_announcements.py`)
- 透過港交所披露易 `activestock_sehk_c.json` 與 `titleSearchServlet.do` 抓取過去 **24 個月**公告標題與日期（支援繁英關鍵字，失敗自動回退 Playwright，延遲 `1.0–2.0` 秒）。
- **60 日事件去重**：同一類型（合股／供股）相隔 `<= 60` 日的連續公告合併為 1 次獨立事件，並判定是否已有完成／結果公告。
- **財技分類**：
  - `EXCLUDE_SERIAL_DILUTER`（⚫ 慣性合供老千股）：2 年內獨立合股＋供股總次數 `>= 2` 次 → **直接剔除**。
  - `HIGH_RISK_ONGOING`（🔴 合供進行中(高危)）：近 30 日內有未完成合供公告 → 標紅並排在報告最底。
  - `DRIED_UP_LAUNCH`（⭐ 供乾起飛）：非慣性合供股（`<= 1` 次）＋完成公告距今 `30–90` 日＋CCASS 滿足歸邊（`top5_pct >= 75%` 或 `top5_delta_5d >= +2.0%`）→ **置頂優先顯示**。
  - `NORMAL`：正常。

### 第三層 B：大股東／董事權益披露監控 (`hkex_sdi.py`)
- 透過港交所 `di.hkex.com.hk` 查詢過去 **30 日**「主要股東」及「董事」所有申報紀錄（失敗自動回退 Playwright，延遲 `1.5–2.5` 秒）。
- 依 HKEX Part XV 事件代碼（`1001`/`1101` 場內增持、`120x`/`160x` 減持等）與好倉 `(L)` 股數解析，輸出：
  - `INSIDER_BUYING`（`💰 內部增持`）：近 30 日出現場內增持且無大額減持。
  - `INSIDER_SELLING`（`⚠️ 內部減持`）：近 30 日出現大股東或董事減持。
  - `NONE`：近 30 日無異動。

### 第四層：圖表突破偵測與深色 K 線繪圖 (`chart_analyzer.py`)
- **箱體橫行突破（主軸訊號）**：以過去 20 日／60 日（不含今日）最高價作箱頂阻力；若今日收市價企穿 20 日頂標記 `🚀 突破20日頂`，同時企穿 60 日頂則升級為 `🚀 突破60日頂`。
- **均線糾結：一陽穿三線（輔助標籤）**：當 `MA5`/`MA10`/`MA20` 極度糾結（`(max - min) / min <= 4%`），且今日陽燭開市價低於或等於三線最高值、收市企穩三線之上，標記 `⚡ 一陽穿三線`。
- **深色 K 線圖（`docs/charts/{ticker}.HK.png`）**：使用 `mplfinance` 繪製 60 日深色終端風 K 線（港股升綠跌紅、成交量、MA5/10/20、黃色虛線 20 日阻力與突破向上標記），並自動清理非本輪入圍股舊圖；Telegram 推送完文字總覽後再以 `sendPhoto` 附上排名前 `MAX_TG_CHARTS`（5）張圖表。

### 報告排序優先級（由高至低）
1. 同時觸發 `⭐ 供乾起飛` + `💰 內部增持`（最高級別黃金訊號）
2. `⭐ 供乾起飛` 或 `💰 內部增持`
3. 一般 CCASS 歸邊異動股（`🔥 高度歸邊` / `📈 莊家收貨` / `🏦 實物入倉異動`）
4. 帶有 `⚠️ 內部減持` 或 `🔴 合供進行中(高危)` 的警示股（排在最底）

---

## 🚀 快速開始

### 1. 安裝依賴
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. 本地測試（Dry-Run）
單獨測試指定港股的 CCASS、近 2 年合供財技及近 30 日 SDI 權益披露：
```bash
python main.py --test-ticker 00700 --dry-run
```

執行完整四層流水線（僅終端機輸出，不發送 Telegram）：
```bash
python main.py --dry-run
```

### 3. 發送 Telegram 通知
```bash
export TG_BOT_TOKEN="你的_Telegram_Bot_Token"
export TG_CHAT_ID="你的_Chat_ID"
python main.py
```

---

## 🤖 GitHub Actions 自動化設定

工作流檔案位於 `.github/workflows/hk_smallcap_radar.yml`，逢星期一至五 **UTC 12:30（香港時間 20:30）** 自動執行，支援 `workflow_dispatch` 手動運行。

請於 GitHub 儲存庫設定 **Settings → Secrets and variables → Actions**：
- `TG_BOT_TOKEN`：Telegram Bot Token
- `TG_CHAT_ID`：個人或群組的 Chat ID

---

## 📱 GitHub Pages 手機 Dashboard & iPhone 捷徑一鍵觸發

### 1. 啟用 GitHub Pages
1. 前往 GitHub 儲存庫 **Settings → Pages**。
2. **Source** 選擇 **Deploy from a branch**，分支選擇 `main`，資料夾選擇 `/docs`，點擊 **Save**。
3. 稍候 1 分鐘即可透過 `https://<你的用戶名>.github.io/<儲存庫名稱>/` 在 iPhone Safari 開啟並點擊 **分享 → 加入主畫面（Add to Home Screen）**。

### 2. 設定 iPhone 捷徑（Shortcuts）一鍵即時掃描
1. 在 GitHub 產生一個 Fine-grained Personal Access Token（需勾選該 repo 的 **Actions: Read and write** 權限）。
2. 在 iPhone「捷徑」新增動作 **取得 URL 內容（Get Contents of URL）**：
   - **URL**：`https://api.github.com/repos/<你的用戶名>/<儲存庫名稱>/actions/workflows/hk_smallcap_radar.yml/dispatches`
   - **方法**：`POST`
   - **標頭（Headers）**：
     - `Accept`: `application/vnd.github+json`
     - `Authorization`: `Bearer <你的_GitHub_PAT>`
     - `X-GitHub-Api-Version`: `2022-11-28`
   - **要求內文（JSON）**：
     ```json
     {
       "ref": "main",
       "inputs": {}
     }
     ```
3. 觸發後約 1–2 分鐘，系統會自動完成掃描、更新 `docs/data/`（標記為「👆 手動觸發」）並推送 Telegram 通知。

---

## ⚠️ 免責聲明

本專案僅供市場數據自動化研究與學習用途，不構成任何投資建議。港股細價股波動、財技攤薄及流動性風險極高，請審慎評估並自行承擔風險。
