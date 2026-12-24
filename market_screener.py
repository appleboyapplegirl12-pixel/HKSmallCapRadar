"""Layer 1: HK small-cap price & volume anomaly screener."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

import pandas as pd
import yfinance as yf

import config

logger = logging.getLogger(__name__)


@dataclass
class ScreenedStock:
    """Represents a HK stock that passed Layer 1 price/volume screening."""

    code: str               # 5-digit HKEX code, e.g. "08483"
    yf_ticker: str          # Yahoo Finance ticker, e.g. "8483.HK"
    name: str
    price: float
    change_pct: float
    turnover: float
    market_cap: float
    volume: float
    rvol: float
    range_20d_pct: float


def normalize_hk_code(raw_code: str) -> str:
    """Normalize any HK stock symbol to 5-digit zero-padded format (e.g. '00700')."""
    cleaned = str(raw_code).strip().upper()
    if cleaned.endswith(".HK"):
        cleaned = cleaned[:-3]
    digits = "".join(ch for ch in cleaned if ch.isdigit())
    if not digits:
        raise ValueError(f"Invalid HK stock code: {raw_code!r}")
    return str(int(digits)).zfill(5)


def to_yf_ticker(code_5digit: str) -> str:
    """Convert 5-digit HKEX code to Yahoo Finance ticker (e.g. '00700' -> '0700.HK')."""
    num = int(normalize_hk_code(code_5digit))
    return f"{num:04d}.HK"


def _find_column(df: pd.DataFrame, candidates: Iterable[str]) -> Optional[str]:
    """Return the first matching column name from candidates."""
    for col in candidates:
        if col in df.columns:
            return col
    return None


def _to_float(val: object) -> Optional[float]:
    """Safely convert a value to float, returning None if NaN/invalid."""
    if val is None:
        return None
    try:
        f = float(val)
        if pd.isna(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def _load_fallback_codes(path: Path) -> List[str]:
    """Load 5-digit HK stock codes from fallback watchlist file."""
    if not path.exists():
        logger.warning("Fallback watchlist file not found: %s", path)
        return []

    codes: List[str] = []
    seen = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            code = normalize_hk_code(line)
        except ValueError:
            logger.warning("Skipping invalid code in fallback watchlist: %r", line)
            continue
        if code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _fetch_sina_hk_spot_by_turnover() -> pd.DataFrame:
    """Fetch active HK stocks from Sina Finance sorted by turnover desc.

    Stops early once turnover drops below MIN_TURNOVER_HKD, avoiding unnecessary
    requests across thousands of illiquid stocks.
    """
    import requests

    url = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHKStockData"
    session = requests.Session()
    session.headers.update({"User-Agent": config.USER_AGENT})

    rows: List[dict] = []
    for page in range(1, 30):
        params = {
            "page": str(page),
            "num": "80",
            "sort": "amount",
            "asc": "0",
            "node": "qbgg_hk",
            "_s_r_a": "page",
        }
        data_json = None
        last_err: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = session.get(url, params=params, timeout=15)
                resp.raise_for_status()
                data_json = resp.json()
                break
            except Exception as exc:
                last_err = exc
        if data_json is None:
            if rows:
                logger.warning("Sina page %d failed (%s); continuing with %d fetched rows.", page, last_err, len(rows))
                break
            raise RuntimeError(f"Sina HK spot failed on page {page}: {last_err}")

        if not data_json:
            break

        rows.extend(data_json)

        # Since results are sorted by amount descending, stop once page tail < MIN_TURNOVER_HKD
        tail_amounts = [_to_float(item.get("amount")) for item in data_json if _to_float(item.get("amount")) is not None]
        if tail_amounts and min(tail_amounts) < config.MIN_TURNOVER_HKD:
            break

    if not rows:
        raise RuntimeError("Sina HK spot returned empty data")

    df = pd.DataFrame(rows).rename(
        columns={
            "symbol": "代码",
            "name": "中文名称",
            "lasttrade": "最新价",
            "pricechange": "涨跌额",
            "changepercent": "涨跌幅",
            "volume": "成交量",
            "amount": "成交额",
        }
    )
    logger.info("Sina HK spot (turnover-sorted) returned %d active HK stocks", len(df))
    return df


def _fetch_spot_from_akshare() -> pd.DataFrame:
    """Fetch full HK spot market snapshot via akshare (Eastmoney first, then Sina)."""
    import akshare as ak  # Lazy import so module still loads if akshare fails

    logger.info("Fetching HK spot market data via akshare (stock_hk_spot_em)...")
    try:
        df = ak.stock_hk_spot_em()
        if df is not None and not df.empty:
            logger.info("akshare stock_hk_spot_em returned %d HK stocks", len(df))
            return df
        raise RuntimeError("akshare stock_hk_spot_em returned empty DataFrame")
    except Exception as em_exc:
        logger.warning(
            "akshare stock_hk_spot_em failed (%s); trying Sina active HK spot...",
            em_exc,
        )

    return _fetch_sina_hk_spot_by_turnover()


def _fetch_pool_from_fallback_yfinance(watchlist_path: Path) -> List[dict]:
    """Fallback pool builder: read local watchlist and fetch spot metrics via yfinance."""
    codes = _load_fallback_codes(watchlist_path)
    if not codes:
        logger.warning("Fallback watchlist is empty; no stocks to screen.")
        return []

    logger.info("Using fallback watchlist (%d symbols) with yfinance...", len(codes))
    pool: List[dict] = []
    for code in codes:
        yf_ticker = to_yf_ticker(code)
        try:
            tk = yf.Ticker(yf_ticker)
            hist = tk.history(period="5d", auto_adjust=False)
            if hist is None or len(hist) < 2:
                continue

            latest = hist.iloc[-1]
            prev = hist.iloc[-2]
            price = _to_float(latest.get("Close"))
            prev_close = _to_float(prev.get("Close"))
            volume = _to_float(latest.get("Volume")) or 0.0
            if not price or not prev_close or prev_close <= 0:
                continue

            change_pct = (price - prev_close) / prev_close * 100.0
            turnover = price * volume

            info = {}
            try:
                info = tk.info or {}
            except Exception:
                info = {}
            market_cap = _to_float(info.get("marketCap"))

            name = info.get("shortName") or info.get("longName") or code
            pool.append(
                {
                    "code": code,
                    "yf_ticker": yf_ticker,
                    "name": str(name),
                    "price": price,
                    "change_pct": change_pct,
                    "turnover": turnover,
                    "volume": volume,
                    "market_cap": market_cap,
                }
            )
        except Exception as exc:
            logger.debug("Fallback yfinance fetch failed for %s: %s", yf_ticker, exc)
            continue

    return pool


def _get_yfinance_market_cap(yf_ticker: str) -> Optional[float]:
    """Fetch market cap in HKD for a single ticker via yfinance."""
    try:
        tk = yf.Ticker(yf_ticker)
        info = tk.info or {}
        mc = _to_float(info.get("marketCap"))
        return mc if mc and mc > 0 else None
    except Exception:
        return None


def _build_initial_pool(watchlist_path: Path) -> List[dict]:
    """Get initial HK small-cap candidates filtered by price, turnover, change%, and market cap (if available)."""
    df: Optional[pd.DataFrame] = None
    try:
        df = _fetch_spot_from_akshare()
    except Exception as exc:
        logger.warning("akshare spot fetch failed (%s); switching to local fallback watchlist.", exc)
        raw_pool = _fetch_pool_from_fallback_yfinance(watchlist_path)
        return _filter_basic_criteria(raw_pool, require_market_cap=True)

    code_col = _find_column(df, ["代码", "代碼", "symbol", "code"])
    name_col = _find_column(df, ["名称", "名稱", "中文名称", "中文名稱", "name"])
    price_col = _find_column(df, ["最新价", "最新價", "price", "close"])
    chg_col = _find_column(df, ["涨跌幅", "漲跌幅", "change_pct", "pct_chg"])
    vol_col = _find_column(df, ["成交量", "volume"])
    turn_col = _find_column(df, ["成交额", "成交額", "turnover", "amount"])
    mcap_col = _find_column(df, ["总市值", "總市值", "market_cap"])

    if not all([code_col, price_col, chg_col, turn_col]):
        logger.warning(
            "Unexpected columns from akshare (%s); switching to fallback watchlist.",
            list(df.columns),
        )
        raw_pool = _fetch_pool_from_fallback_yfinance(watchlist_path)
        return _filter_basic_criteria(raw_pool, require_market_cap=True)

    # Pre-filter price, turnover, and daily change%
    work = df.copy()
    work["_price"] = pd.to_numeric(work[price_col], errors="coerce")
    work["_chg"] = pd.to_numeric(work[chg_col], errors="coerce")
    work["_turn"] = pd.to_numeric(work[turn_col], errors="coerce")
    work["_vol"] = pd.to_numeric(work[vol_col], errors="coerce") if vol_col else 0.0
    work["_mcap"] = pd.to_numeric(work[mcap_col], errors="coerce") if mcap_col else pd.NA

    has_mcap = mcap_col is not None and work["_mcap"].notna().any()
    mask = (
        work["_price"].between(config.MIN_PRICE_HKD, config.MAX_PRICE_HKD)
        & (work["_turn"] >= config.MIN_TURNOVER_HKD)
        & work["_chg"].between(config.MIN_CHANGE_PCT, config.MAX_CHANGE_PCT)
    )
    if has_mcap:
        mask = mask & work["_mcap"].between(config.MIN_MARKET_CAP_HKD, config.MAX_MARKET_CAP_HKD)

    filtered = work.loc[mask].copy()
    logger.info(
        "After initial spot filters (price/turnover/change%s): %d stocks",
        "/mcap" if has_mcap else "",
        len(filtered),
    )

    pool: List[dict] = []
    for _, row in filtered.iterrows():
        raw_code = str(row[code_col]).strip()
        try:
            code = normalize_hk_code(raw_code)
        except ValueError:
            continue

        # Exclude structured products / warrants / CBBCs (>= 10000) and ETFs (02800-03199, 03400-03499)
        code_int = int(code)
        if code_int >= 10000 or (2800 <= code_int <= 3199) or (3400 <= code_int <= 3499):
            continue

        yf_ticker = to_yf_ticker(code)
        name = str(row[name_col]).strip() if name_col else code
        price = float(row["_price"])
        change_pct = float(row["_chg"])
        turnover = float(row["_turn"])
        volume = float(row["_vol"]) if pd.notna(row["_vol"]) else (turnover / price if price > 0 else 0.0)
        market_cap = _to_float(row["_mcap"]) if has_mcap else None

        pool.append(
            {
                "code": code,
                "yf_ticker": yf_ticker,
                "name": name,
                "price": price,
                "change_pct": change_pct,
                "turnover": turnover,
                "volume": volume,
                "market_cap": market_cap,
            }
        )

    return _filter_basic_criteria(pool, require_market_cap=has_mcap)


def _filter_basic_criteria(pool: List[dict], require_market_cap: bool = True) -> List[dict]:
    """Filter raw candidate dicts by basic market cap, price, turnover, and change% rules."""
    result: List[dict] = []
    for item in pool:
        price = _to_float(item.get("price"))
        change_pct = _to_float(item.get("change_pct"))
        turnover = _to_float(item.get("turnover"))
        market_cap = _to_float(item.get("market_cap"))
        if None in (price, change_pct, turnover):
            continue
        if not (config.MIN_PRICE_HKD <= price <= config.MAX_PRICE_HKD):
            continue
        if turnover < config.MIN_TURNOVER_HKD:
            continue
        if not (config.MIN_CHANGE_PCT <= change_pct <= config.MAX_CHANGE_PCT):
            continue
        if require_market_cap:
            if market_cap is None or not (config.MIN_MARKET_CAP_HKD <= market_cap <= config.MAX_MARKET_CAP_HKD):
                continue
        result.append(item)
    return result


def _compute_metrics_from_history(
    hist: pd.DataFrame,
    spot_volume: float,
) -> Optional[tuple[float, float]]:
    """Compute (RVOL, 20D_Range%) from a 3-month daily OHLCV DataFrame.

    Uses the 20 trading days *prior* to the latest bar as the baseline so that
    today's breakout bar does not distort the historical average volume or
    prior consolidation range.
    """
    if hist is None or hist.empty:
        return None

    if isinstance(hist.columns, pd.MultiIndex):
        hist = hist.copy()
        hist.columns = [col[0] for col in hist.columns]

    required_cols = {"High", "Low", "Close", "Volume"}
    if not required_cols.issubset(set(hist.columns)):
        return None

    hist = hist.dropna(subset=["High", "Low", "Close", "Volume"])
    lookback = config.LOOKBACK_DAYS_PRICE_VOL
    if len(hist) < lookback + 1:
        return None

    prior_window = hist.iloc[-(lookback + 1) : -1]
    latest_bar = hist.iloc[-1]

    avg_vol_20d = float(prior_window["Volume"].mean())
    if avg_vol_20d <= 0:
        return None

    latest_yf_vol = float(latest_bar["Volume"])
    today_vol = spot_volume if spot_volume > 0 else latest_yf_vol
    if today_vol <= 0:
        return None

    rvol = today_vol / avg_vol_20d

    high_20d = float(prior_window["High"].max())
    low_20d = float(prior_window["Low"].min())
    if low_20d <= 0:
        return None

    range_20d_pct = (high_20d - low_20d) / low_20d * 100.0
    return rvol, range_20d_pct


def _batch_download_histories(yf_tickers: List[str]) -> dict[str, pd.DataFrame]:
    """Batch-download 3-month daily histories via yfinance for speed."""
    if not yf_tickers:
        return {}

    histories: dict[str, pd.DataFrame] = {}
    if len(yf_tickers) == 1:
        tk = yf_tickers[0]
        try:
            df = yf.download(
                tk,
                period=config.YFINANCE_HISTORY_PERIOD,
                interval="1d",
                auto_adjust=False,
                progress=False,
                threads=False,
            )
            if df is not None and not df.empty:
                histories[tk] = df
        except Exception as exc:
            logger.debug("yfinance download failed for %s: %s", tk, exc)
        return histories

    try:
        raw = yf.download(
            tickers=yf_tickers,
            period=config.YFINANCE_HISTORY_PERIOD,
            interval="1d",
            group_by="ticker",
            auto_adjust=False,
            progress=False,
            threads=True,
        )
        if raw is not None and not raw.empty:
            if isinstance(raw.columns, pd.MultiIndex):
                level0 = set(raw.columns.get_level_values(0))
                for tk in yf_tickers:
                    if tk in level0:
                        histories[tk] = raw[tk]
            else:
                histories[yf_tickers[0]] = raw
    except Exception as exc:
        logger.warning("Batch yfinance download failed (%s); falling back to single downloads.", exc)
        for tk in yf_tickers:
            try:
                df = yf.download(
                    tk,
                    period=config.YFINANCE_HISTORY_PERIOD,
                    interval="1d",
                    auto_adjust=False,
                    progress=False,
                    threads=False,
                )
                if df is not None and not df.empty:
                    histories[tk] = df
            except Exception:
                continue

    return histories


def screen_small_caps(
    watchlist_path: Path = config.FALLBACK_WATCHLIST_FILE,
    max_candidates: int = config.MAX_CANDIDATES_FOR_CCASS,
) -> List[ScreenedStock]:
    """Run Layer 1 screening and return up to `max_candidates` stocks sorted by RVOL desc."""
    initial_pool = _build_initial_pool(watchlist_path)
    logger.info("Initial pool entering historical RVOL/20D-Range check: %d stocks", len(initial_pool))

    if not initial_pool:
        return []

    tickers = [item["yf_ticker"] for item in initial_pool]
    histories = _batch_download_histories(tickers)

    qualified: List[ScreenedStock] = []
    for item in initial_pool:
        hist = histories.get(item["yf_ticker"])
        metrics = _compute_metrics_from_history(hist, item.get("volume", 0.0))
        if metrics is None:
            continue

        rvol, range_20d_pct = metrics
        if rvol < config.MIN_RVOL or range_20d_pct >= config.MAX_20D_RANGE_PCT:
            continue

        # Verify market cap (100M - 1.5B HKD) if not already provided by spot feed
        market_cap = _to_float(item.get("market_cap"))
        if market_cap is None:
            market_cap = _get_yfinance_market_cap(item["yf_ticker"])
            if market_cap is None:
                logger.debug("Skipping %s: unable to determine market cap", item["code"])
                continue
            if not (config.MIN_MARKET_CAP_HKD <= market_cap <= config.MAX_MARKET_CAP_HKD):
                continue

        qualified.append(
            ScreenedStock(
                code=item["code"],
                yf_ticker=item["yf_ticker"],
                name=item["name"],
                price=float(item["price"]),
                change_pct=float(item["change_pct"]),
                turnover=float(item["turnover"]),
                market_cap=float(market_cap),
                volume=float(item["volume"]),
                rvol=round(rvol, 2),
                range_20d_pct=round(range_20d_pct, 2),
            )
        )

    qualified.sort(key=lambda s: s.rvol, reverse=True)
    top_candidates = qualified[:max_candidates]
    logger.info(
        "Layer 1 complete: %d stocks passed all criteria (mcap 1-15億, RVOL>=%.1f, 20D_Range<%.1f%%); returning top %d.",
        len(qualified),
        config.MIN_RVOL,
        config.MAX_20D_RANGE_PCT,
        len(top_candidates),
    )
    return top_candidates
