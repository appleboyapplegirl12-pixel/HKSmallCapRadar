"""HKSmallCapRadar configuration settings."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# Timezone
HK_TIMEZONE = "Asia/Hong_Kong"

# Layer 1: Market Screener (Price & Volume Anomaly)
MIN_MARKET_CAP_HKD = 100_000_000        # 1 億港元
MAX_MARKET_CAP_HKD = 1_500_000_000      # 15 億港元
MIN_PRICE_HKD = 0.10                    # 0.10 港元
MAX_PRICE_HKD = 3.00                    # 3.00 港元
MIN_TURNOVER_HKD = 2_000_000            # 200 萬港元
MIN_CHANGE_PCT = 1.0                    # +1.0%
MAX_CHANGE_PCT = 12.0                   # +12.0%

MIN_RVOL = 3.0                          # 相對成交量 >= 3.0
MAX_20D_RANGE_PCT = 25.0                # 過去 20 日波幅 < 25%
LOOKBACK_DAYS_PRICE_VOL = 20            # 量價基準回溯交易日數
YFINANCE_HISTORY_PERIOD = "3mo"         # 過去 3 個月日線
MAX_CANDIDATES_FOR_CCASS = 15           # 最多取前 15 隻進入第二層

FALLBACK_WATCHLIST_FILE = BASE_DIR / "watchlist_fallback.txt"

# Layer 2: HKEXnews CCASS Scraper
CCASS_URL = "https://www3.hkexnews.hk/sdw/search/searchsdw_c.aspx"
CCASS_LOOKBACK_TRADING_DAYS = 5         # 與 5 個交易日前比較
CCASS_MAX_BACKTRACK_DAYS = 10           # 最多往前跳過無數據日回溯 10 日
CCASS_DELAY_MIN_SEC = 1.5               # 請求間最小隨機延遲（秒）
CCASS_DELAY_MAX_SEC = 3.0               # 請求間最大隨機延遲（秒）
CCASS_REQUEST_TIMEOUT = 25              # HTTP 請求超時（秒）
PLAYWRIGHT_TIMEOUT_MS = 30_000          # Playwright 頁面超時（毫秒）

# Layer 3A: HKEXnews Corporate Actions (Consolidation / Rights Issue)
HKEX_ACTIVE_STOCKS_URL = "https://www1.hkexnews.hk/ncms/script/eds/activestock_sehk_c.json"
HKEX_TITLE_SEARCH_URL = "https://www1.hkexnews.hk/search/titleSearchServlet.do"
LOOKBACK_MONTHS = 24                    # 追蹤過去 24 個月財技公告
MAX_CORP_ACTIONS_2Y = 2                 # 2 年內獨立合股+供股 >= 2 次判定為老千股剔除
EVENT_MERGE_DAYS = 60                   # 同類型公告相隔 <= 60 日合併為 1 次事件
ONGOING_WINDOW_DAYS = 30                # 最近 30 日有未完成合供公告視為高危進行中
LAUNCH_MIN_DAYS = 30                    # 供乾起飛：完成公告距今最少 30 日
LAUNCH_MAX_DAYS = 90                    # 供乾起飛：完成公告距今最多 90 日
HKEX_ANN_DELAY_MIN_SEC = 1.0            # 公告請求間最小延遲（秒）
HKEX_ANN_DELAY_MAX_SEC = 2.0            # 公告請求間最大延遲（秒）

# Layer 3B: HKEX Disclosure of Interests (SDI)
HKEX_SDI_SEARCH_URL = "https://di.hkex.com.hk/di/NSSrchCorp.aspx"
HKEX_SDI_CORP_LIST_URL = "https://di.hkex.com.hk/di/NSSrchCorpList.aspx"
SDI_LOOKBACK_DAYS = 30                  # 追蹤過去 30 日大股東/董事權益披露
SDI_DELAY_MIN_SEC = 1.5                 # SDI 請求間最小延遲（秒）
SDI_DELAY_MAX_SEC = 2.5                 # SDI 請求間最大延遲（秒）
HKEX_REQUEST_TIMEOUT = 25               # 港交所請求超時（秒）

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Scoring & Signal Tag Thresholds
TAG_HIGH_CONCENTRATION_PCT = 75.0       # 🔥 高度歸邊: top5_pct >= 75%
TAG_ACCUMULATION_DELTA_PCT = 2.0        # 📈 莊家收貨: top5_delta_5d >= +2.0%
TAG_PHYSICAL_DEPOSIT_DELTA_PCT = 3.0    # 🏦 實物入倉異動: ccass_total_delta_5d >= +3.0%

# Telegram Notification
TG_BOT_TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "").strip()
TELEGRAM_API_BASE = "https://api.telegram.org"
TELEGRAM_MAX_MESSAGE_LEN = 4000
MAX_TG_CHARTS = 5                       # Telegram 單次最多發送前 5 張 K 線突破圖

# Layer 4: Chart Breakout & Dark K-Line Plotting
MA_CONVERGENCE_PCT = 0.04               # MA5/MA10/MA20 糾結門檻 (4%)
CHART_LOOKBACK_DAYS = 60                # K 線圖顯示最近 60 個交易日

# GitHub Pages Dashboard Export
DASHBOARD_DIR = BASE_DIR / "docs"
DASHBOARD_DATA_DIR = DASHBOARD_DIR / "data"
DASHBOARD_CHARTS_DIR = DASHBOARD_DIR / "charts"
DASHBOARD_HISTORY_DAYS = 60

