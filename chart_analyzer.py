"""Layer 4: Chart breakout detection (Box Breakout & MA Convergence) and dark K-line plotting."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, List, Optional

import matplotlib
matplotlib.use("Agg")  # Headless backend safe for macOS CLI & GitHub Actions Ubuntu

import matplotlib.pyplot as plt
import mplfinance as mpf
import numpy as np
import pandas as pd
import yfinance as yf

import config
from market_screener import normalize_hk_code, to_yf_ticker

logger = logging.getLogger(__name__)


@dataclass
class ChartAnalysis:
    """Breakout signals and generated dark K-line chart info for a single HK stock."""

    stock_code: str
    latest_close: float
    latest_open: float
    pct_change: float
    rvol: Optional[float]
    resistance_20d: Optional[float]
    resistance_60d: Optional[float]
    breakout_pct: Optional[float]
    is_box_breakout: bool = False
    box_breakout_tag: Optional[str] = None     # "🚀 突破20日頂" or "🚀 突破60日頂"
    is_ma_breakout: bool = False               # "⚡ 一陽穿三線"
    ma5: Optional[float] = None
    ma10: Optional[float] = None
    ma20: Optional[float] = None
    ma_spread_pct: Optional[float] = None
    chart_path: Optional[Path] = None
    chart_url: Optional[str] = None            # e.g. "charts/00124.HK.png"
    tags: List[str] = field(default_factory=list)


def _normalize_ohlcv_df(df: pd.DataFrame) -> pd.DataFrame:
    """Clean yfinance OHLCV DataFrame for breakout calculation and mplfinance plotting."""
    if df is None or df.empty:
        return pd.DataFrame()

    work = df.copy()
    if isinstance(work.columns, pd.MultiIndex):
        work.columns = [col[0] for col in work.columns]

    required = ["Open", "High", "Low", "Close", "Volume"]
    if not set(required).issubset(set(work.columns)):
        return pd.DataFrame()

    work = work[required].copy()
    for col in required:
        work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work.dropna(subset=["Open", "High", "Low", "Close"])
    work["Volume"] = work["Volume"].fillna(0.0)

    if not isinstance(work.index, pd.DatetimeIndex):
        work.index = pd.to_datetime(work.index)
    if work.index.tz is not None:
        work.index = work.index.tz_localize(None)

    work = work.sort_index()
    work = work[~work.index.duplicated(keep="last")]
    return work


def fetch_chart_history(stock_code: str, period: str = "6mo") -> pd.DataFrame:
    """Fetch daily OHLCV via yfinance (6 months ensures full 60D chart + MA20 warm-up)."""
    code = normalize_hk_code(stock_code)
    yf_ticker = to_yf_ticker(code)
    try:
        raw = yf.download(
            yf_ticker,
            period=period,
            interval="1d",
            auto_adjust=False,
            progress=False,
            threads=False,
        )
    except Exception as exc:
        logger.warning("yfinance history download failed for %s: %s", yf_ticker, exc)
        return pd.DataFrame()
    return _normalize_ohlcv_df(raw)


def detect_chart_breakouts(
    stock_code: str,
    hist: pd.DataFrame,
    rvol_override: Optional[float] = None,
    price_override: Optional[float] = None,
    pct_change_override: Optional[float] = None,
) -> Optional[ChartAnalysis]:
    """Detect 20D/60D Box Breakout and MA5/10/20 Convergence ('One Bull Candle Piercing 3 MAs')."""
    code = normalize_hk_code(stock_code)
    df = _normalize_ohlcv_df(hist)
    if len(df) < 21:
        logger.warning("Not enough OHLCV bars (%d) for chart analysis on %s.", len(df), code)
        return None

    df = df.copy()
    df["MA5"] = df["Close"].rolling(5).mean()
    df["MA10"] = df["Close"].rolling(10).mean()
    df["MA20"] = df["Close"].rolling(20).mean()

    latest = df.iloc[-1]
    prev = df.iloc[-2]

    latest_close = float(price_override) if price_override and price_override > 0 else float(latest["Close"])
    latest_open = float(latest["Open"])
    prev_close = float(prev["Close"])
    if pct_change_override is not None:
        pct_change = float(pct_change_override)
    elif prev_close > 0:
        pct_change = (latest_close - prev_close) / prev_close * 100.0
    else:
        pct_change = 0.0

    # RVOL fallback calculation when invoked standalone (e.g. --test-ticker)
    rvol: Optional[float] = rvol_override
    if rvol is None:
        prior_20_vol = float(df["Volume"].iloc[-21:-1].mean())
        today_vol = float(latest["Volume"])
        if prior_20_vol > 0 and today_vol > 0:
            rvol = round(today_vol / prior_20_vol, 2)

    # 1. Box consolidation breakout: past 20D & 60D High (excluding today)
    prior_20 = df.iloc[-21:-1]
    resistance_20d = float(prior_20["High"].max()) if not prior_20.empty else None

    prior_60 = df.iloc[-61:-1] if len(df) >= 61 else df.iloc[:-1]
    resistance_60d = float(prior_60["High"].max()) if not prior_60.empty else None

    breakout_pct: Optional[float] = None
    is_box_breakout = False
    box_breakout_tag: Optional[str] = None

    if resistance_20d is not None and resistance_20d > 0:
        breakout_pct = round((latest_close - resistance_20d) / resistance_20d * 100.0, 2)
        if latest_close > resistance_20d:
            is_box_breakout = True
            if resistance_60d is not None and resistance_60d > 0 and latest_close > resistance_60d:
                box_breakout_tag = "🚀 突破60日頂"
            else:
                box_breakout_tag = "🚀 突破20日頂"

    # 2. MA convergence: One Bull Candle Piercing 3 MAs (MA5, MA10, MA20)
    ma5 = float(latest["MA5"]) if pd.notna(latest["MA5"]) else None
    ma10 = float(latest["MA10"]) if pd.notna(latest["MA10"]) else None
    ma20 = float(latest["MA20"]) if pd.notna(latest["MA20"]) else None

    ma_spread_pct: Optional[float] = None
    is_ma_breakout = False
    if None not in (ma5, ma10, ma20):
        ma_vals = [ma5, ma10, ma20]
        ma_min = min(ma_vals)
        ma_max = max(ma_vals)
        if ma_min > 0:
            spread_ratio = (ma_max - ma_min) / ma_min
            ma_spread_pct = round(spread_ratio * 100.0, 2)
            is_bull_candle = latest_close > latest_open
            if (
                spread_ratio <= config.MA_CONVERGENCE_PCT
                and is_bull_candle
                and latest_open <= ma_max
                and latest_close > ma_max
            ):
                is_ma_breakout = True

    tags: List[str] = []
    if box_breakout_tag:
        tags.append(box_breakout_tag)
    if is_ma_breakout:
        tags.append("⚡ 一陽穿三線")

    return ChartAnalysis(
        stock_code=code,
        latest_close=round(latest_close, 3),
        latest_open=round(latest_open, 3),
        pct_change=round(pct_change, 2),
        rvol=round(rvol, 2) if rvol is not None else None,
        resistance_20d=round(resistance_20d, 3) if resistance_20d is not None else None,
        resistance_60d=round(resistance_60d, 3) if resistance_60d is not None else None,
        breakout_pct=breakout_pct,
        is_box_breakout=is_box_breakout,
        box_breakout_tag=box_breakout_tag,
        is_ma_breakout=is_ma_breakout,
        ma5=round(ma5, 3) if ma5 is not None else None,
        ma10=round(ma10, 3) if ma10 is not None else None,
        ma20=round(ma20, 3) if ma20 is not None else None,
        ma_spread_pct=ma_spread_pct,
        tags=tags,
    )


def plot_dark_kline_chart(
    analysis: ChartAnalysis,
    hist: pd.DataFrame,
    charts_dir: Path = config.DASHBOARD_CHARTS_DIR,
    lookback_days: int = config.CHART_LOOKBACK_DAYS,
) -> Path:
    """Render a dark-mode 60-day HK candlestick chart PNG with MA5/10/20, 20D resistance & breakout marker."""
    df = _normalize_ohlcv_df(hist)
    if df.empty:
        raise ValueError(f"Cannot plot chart for {analysis.stock_code}: empty OHLCV DataFrame")

    df = df.copy()
    df["MA5"] = df["Close"].rolling(5).mean()
    df["MA10"] = df["Close"].rolling(10).mean()
    df["MA20"] = df["Close"].rolling(20).mean()

    plot_df = df.tail(lookback_days).copy()
    charts_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{analysis.stock_code}.HK.png"
    out_path = charts_dir / filename

    # HK dark financial terminal palette: Up=Green (#22c55e), Down=Red (#ef4444), BG=#0f172a
    mc = mpf.make_marketcolors(
        up="#22c55e",
        down="#ef4444",
        edge={"up": "#22c55e", "down": "#ef4444"},
        wick={"up": "#22c55e", "down": "#ef4444"},
        volume={"up": "#22c55e", "down": "#ef4444"},
        ohlc="inherit",
    )

    style = mpf.make_mpf_style(
        base_mpf_style="nightclouds",
        marketcolors=mc,
        facecolor="#0f172a",
        figcolor="#0f172a",
        edgecolor="#334155",
        gridcolor="#1e293b",
        gridstyle="--",
        gridaxis="both",
        y_on_right=True,
        rc={
            "font.family": "DejaVu Sans",
            "axes.labelcolor": "#94a3b8",
            "axes.edgecolor": "#334155",
            "xtick.color": "#94a3b8",
            "ytick.color": "#cbd5e1",
            "text.color": "#f1f5f9",
            "figure.facecolor": "#0f172a",
            "axes.facecolor": "#0f172a",
        },
    )

    addplots = []
    if plot_df["MA5"].notna().any():
        addplots.append(mpf.make_addplot(plot_df["MA5"], color="#38bdf8", width=1.1, label="MA5"))
    if plot_df["MA10"].notna().any():
        addplots.append(mpf.make_addplot(plot_df["MA10"], color="#f59e0b", width=1.1, label="MA10"))
    if plot_df["MA20"].notna().any():
        addplots.append(mpf.make_addplot(plot_df["MA20"], color="#c084fc", width=1.2, label="MA20"))

    if analysis.resistance_20d is not None and analysis.resistance_20d > 0:
        res_series = pd.Series(analysis.resistance_20d, index=plot_df.index)
        addplots.append(
            mpf.make_addplot(
                res_series,
                color="#facc15",
                linestyle="--",
                width=1.45,
                label=f"20D Res ${analysis.resistance_20d:.3f}",
            )
        )

    # Highlight latest candle with upward marker if Box Breakout triggered
    if analysis.is_box_breakout:
        marker_series = pd.Series(np.nan, index=plot_df.index, dtype=float)
        price_span = float(plot_df["High"].max() - plot_df["Low"].min())
        offset = max(price_span * 0.045, float(plot_df["High"].iloc[-1]) * 0.015)
        marker_series.iloc[-1] = float(plot_df["High"].iloc[-1]) + offset
        addplots.append(
            mpf.make_addplot(
                marker_series,
                type="scatter",
                marker="^",
                markersize=115,
                color="#facc15",
                edgecolors="#0f172a",
                linewidths=0.8,
            )
        )

    sign = "+" if analysis.pct_change > 0 else ""
    rvol_part = f" | RVOL {analysis.rvol:.1f}x" if analysis.rvol is not None else ""
    badge_parts: List[str] = []
    if analysis.is_box_breakout:
        badge_parts.append("60D BREAKOUT" if analysis.box_breakout_tag and "60" in analysis.box_breakout_tag else "20D BREAKOUT")
    if analysis.is_ma_breakout:
        badge_parts.append("MA PIERCE")
    badge_str = f"  [{' + '.join(badge_parts)}]" if badge_parts else ""

    title = (
        f"{analysis.stock_code}.HK | ${analysis.latest_close:.3f} "
        f"({sign}{analysis.pct_change:.1f}%){rvol_part}{badge_str}"
    )

    fig, axes = mpf.plot(
        plot_df,
        type="candle",
        style=style,
        volume=True,
        addplot=addplots if addplots else None,
        figsize=(9.2, 5.4),
        panel_ratios=(3.4, 1.1),
        datetime_format="%m/%d",
        xrotation=0,
        tight_layout=False,
        returnfig=True,
    )

    # Clean dark header & legend
    fig.suptitle(
        title,
        x=0.04,
        y=0.965,
        ha="left",
        fontsize=12.5,
        fontweight="bold",
        color="#f8fafc",
    )

    price_ax = axes[0]
    price_ax.set_ylabel("HKD", fontsize=9, color="#94a3b8")
    if len(axes) > 2:
        axes[2].set_ylabel("Vol", fontsize=9, color="#94a3b8")

    # Compact legend in top-left of price panel
    handles, labels = price_ax.get_legend_handles_labels()
    if handles:
        leg = price_ax.legend(
            handles,
            labels,
            loc="upper left",
            frameon=True,
            facecolor="#0f172a",
            edgecolor="#334155",
            framealpha=0.86,
            fontsize=8.2,
            ncol=2,
        )
        for txt in leg.get_texts():
            txt.set_color("#e2e8f0")

    fig.subplots_adjust(top=0.90, bottom=0.10, left=0.04, right=0.92, hspace=0.08)
    fig.savefig(out_path, dpi=145, facecolor="#0f172a", bbox_inches="tight", pad_inches=0.20)
    plt.close(fig)

    analysis.chart_path = out_path
    analysis.chart_url = f"charts/{filename}"
    logger.info("Saved dark K-line chart: %s", out_path)
    return out_path


def cleanup_old_charts(
    keep_filenames: Iterable[str],
    charts_dir: Path = config.DASHBOARD_CHARTS_DIR,
) -> int:
    """Delete stale PNG charts in docs/charts/ not in the current round's shortlist."""
    if not charts_dir.exists():
        return 0
    keep = set(keep_filenames)
    removed = 0
    for png in charts_dir.glob("*.png"):
        if png.name not in keep:
            try:
                png.unlink()
                removed += 1
            except OSError as exc:
                logger.warning("Failed to remove old chart %s: %s", png, exc)
    if removed:
        logger.info("Cleaned up %d stale chart PNG(s) in %s.", removed, charts_dir)
    return removed


def analyze_and_plot_chart(
    stock_code: str,
    rvol_override: Optional[float] = None,
    price_override: Optional[float] = None,
    pct_change_override: Optional[float] = None,
    hist: Optional[pd.DataFrame] = None,
    charts_dir: Path = config.DASHBOARD_CHARTS_DIR,
) -> Optional[ChartAnalysis]:
    """Fetch history (if not provided), detect breakouts, and save dark K-line PNG."""
    code = normalize_hk_code(stock_code)
    df = _normalize_ohlcv_df(hist) if hist is not None else fetch_chart_history(code, period="6mo")
    if df.empty:
        return None

    analysis = detect_chart_breakouts(
        stock_code=code,
        hist=df,
        rvol_override=rvol_override,
        price_override=price_override,
        pct_change_override=pct_change_override,
    )
    if analysis is None:
        return None

    plot_dark_kline_chart(analysis, df, charts_dir=charts_dir)
    return analysis
