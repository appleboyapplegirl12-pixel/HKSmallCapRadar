"""Main entrypoint for HKSmallCapRadar (5-stage pipeline with Chart Breakout & K-Line Plotting)."""

from __future__ import annotations

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

import config
from ccass_scraper import CCASSAnalysis, CCASSScraper
from chart_analyzer import (
    ChartAnalysis,
    analyze_and_plot_chart,
    cleanup_old_charts,
)
from dashboard_exporter import export_dashboard_data
from hkex_announcements import (
    STATUS_DRIED_UP_LAUNCH,
    STATUS_EXCLUDE_SERIAL_DILUTER,
    STATUS_HIGH_RISK_ONGOING,
    CorpActionAnalysis,
    HKEXAnnouncementScraper,
)
from hkex_sdi import (
    SDI_INSIDER_BUYING,
    SDI_INSIDER_SELLING,
    HKEXSDIScraper,
    SDIAnalysis,
)
from market_screener import normalize_hk_code, screen_small_caps
from telegram_notifier import (
    format_report_html,
    format_report_plain,
    send_radar_charts,
    send_telegram_message,
)


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def evaluate_signal_tags(
    ccass: Optional[CCASSAnalysis],
    corp_action: Optional[CorpActionAnalysis] = None,
    sdi: Optional[SDIAnalysis] = None,
    chart: Optional[ChartAnalysis] = None,
) -> List[str]:
    """Generate ordered alert tags combining Corp Action, SDI, Chart Breakout, and CCASS signals."""
    tags: List[str] = []

    if corp_action is not None:
        if corp_action.status == STATUS_DRIED_UP_LAUNCH:
            tags.append("⭐ 供乾起飛")
        elif corp_action.status == STATUS_EXCLUDE_SERIAL_DILUTER:
            tags.append("⚫ 慣性合供老千股")

    if sdi is not None and sdi.status == SDI_INSIDER_BUYING:
        tags.append("💰 內部增持")

    if chart is not None:
        if chart.box_breakout_tag:
            tags.append(chart.box_breakout_tag)
        if chart.is_ma_breakout:
            tags.append("⚡ 一陽穿三線")

    if ccass is not None:
        if ccass.top5_pct >= config.TAG_HIGH_CONCENTRATION_PCT:
            tags.append("🔥 高度歸邊")
        if ccass.top5_delta_5d >= config.TAG_ACCUMULATION_DELTA_PCT:
            tags.append("📈 莊家收貨")
        if ccass.ccass_total_delta_5d >= config.TAG_PHYSICAL_DEPOSIT_DELTA_PCT:
            tags.append("🏦 實物入倉異動")

    if sdi is not None and sdi.status == SDI_INSIDER_SELLING:
        tags.append("⚠️ 內部減持")

    if corp_action is not None and corp_action.status == STATUS_HIGH_RISK_ONGOING:
        tags.append("🔴 合供進行中(高危)")

    return tags


def compute_rank_key(item: Dict[str, Any]) -> Tuple[int, int, float, float]:
    """Compute sorting key (descending) prioritizing Chips/CorpAction + Chart Breakout.

    Priority tiers (high -> low):
      5: ⭐ 供乾起飛 + 💰 內部增持 + 圖表突破 (ultimate gold breakout)
      4: 籌碼／財技訊號（供乾／增持／高度歸邊／莊家收貨）＋ 圖表突破（🚀 突破 或 ⚡ 一陽穿三線）
      3: 單獨強訊號（供乾起飛／內部增持／純圖表突破）
      2: 一般 CCASS 歸邊異動股
      1: 帶有 ⚠️ 內部減持 或 🔴 合供進行中(高危) 的警示股（排在最底）
    """
    corp: Optional[CorpActionAnalysis] = item.get("corp_action")
    sdi: Optional[SDIAnalysis] = item.get("sdi")
    ccass: Optional[CCASSAnalysis] = item.get("ccass")
    chart: Optional[ChartAnalysis] = item.get("chart")
    tags: List[str] = item.get("tags") or []

    is_dried_up = corp is not None and corp.status == STATUS_DRIED_UP_LAUNCH
    is_ongoing_risk = corp is not None and corp.status == STATUS_HIGH_RISK_ONGOING
    is_buying = sdi is not None and sdi.status == SDI_INSIDER_BUYING
    is_selling = sdi is not None and sdi.status == SDI_INSIDER_SELLING
    has_chip_signal = (
        is_dried_up
        or is_buying
        or ("🔥 高度歸邊" in tags)
        or ("📈 莊家收貨" in tags)
    )
    has_chart_breakout = chart is not None and (chart.is_box_breakout or chart.is_ma_breakout)

    if is_selling or is_ongoing_risk:
        tier = 1
    elif is_dried_up and is_buying and has_chart_breakout:
        tier = 5
    elif has_chip_signal and has_chart_breakout:
        tier = 4
    elif is_dried_up or is_buying or has_chart_breakout:
        tier = 3
    else:
        tier = 2

    positive_tag_cnt = sum(
        1
        for t in tags
        if t in ("⭐ 供乾起飛", "💰 內部增持", "🚀 突破60日頂", "🚀 突破20日頂", "⚡ 一陽穿三線", "🔥 高度歸邊", "📈 莊家收貨", "🏦 實物入倉異動")
    )
    top5_delta = ccass.top5_delta_5d if ccass else -999.0
    rvol = float(item.get("rvol") or 0.0)
    return (tier, positive_tag_cnt, top5_delta, rvol)


def _run_layer3_for_stock(
    code: str,
    ccass: Optional[CCASSAnalysis],
    ann_scraper: HKEXAnnouncementScraper,
    sdi_scraper: HKEXSDIScraper,
) -> Tuple[Optional[CorpActionAnalysis], Optional[SDIAnalysis]]:
    """Run Layer 3A (announcements) and Layer 3B (SDI) concurrently for one stock."""
    logger = logging.getLogger("HKSmallCapRadar")
    corp_action: Optional[CorpActionAnalysis] = None
    sdi: Optional[SDIAnalysis] = None

    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_ann = pool.submit(ann_scraper.analyze_stock, code, ccass)
        fut_sdi = pool.submit(sdi_scraper.analyze_stock, code)

        try:
            corp_action = fut_ann.result()
        except Exception as exc:
            logger.warning("HKEX announcement lookup failed for %s: %s", code, exc)

        try:
            sdi = fut_sdi.result()
        except Exception as exc:
            logger.warning("HKEX SDI lookup failed for %s: %s", code, exc)

    return corp_action, sdi


def run_test_ticker(ticker: str, dry_run: bool = True) -> int:
    """Test CCASS, 24M Corp Action, 30D SDI, and Chart Breakout + Dark K-Line PNG on one ticker."""
    logger = logging.getLogger("HKSmallCapRadar")
    code = normalize_hk_code(ticker)
    logger.info("Running full single-ticker diagnostic (CCASS + CorpAction + SDI + Chart) for %s ...", code)

    ccass_scraper = CCASSScraper()
    ann_scraper = HKEXAnnouncementScraper()
    sdi_scraper = HKEXSDIScraper()

    ccass = ccass_scraper.analyze_stock(code)
    if ccass is None:
        logger.warning("No recent CCASS data retrieved for %s; continuing with CorpAction, SDI & Chart.", code)

    corp_action, sdi = _run_layer3_for_stock(code, ccass, ann_scraper, sdi_scraper)

    chart: Optional[ChartAnalysis] = None
    try:
        chart = analyze_and_plot_chart(code)
    except Exception as exc:
        logger.warning("Chart analysis/plotting failed for %s: %s", code, exc)

    tags = evaluate_signal_tags(ccass, corp_action, sdi, chart)
    stock_name = ccass.stock_name if ccass else code

    results = [
        {
            "code": code,
            "name": stock_name,
            "price": chart.latest_close if chart else None,
            "change_pct": chart.pct_change if chart else None,
            "rvol": chart.rvol if chart else None,
            "turnover": None,
            "range_20d_pct": None,
            "market_cap": None,
            "ccass": ccass,
            "corp_action": corp_action,
            "sdi": sdi,
            "chart": chart,
            "tags": tags,
        }
    ]

    report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")
    print(format_report_plain(results, report_date=report_date, show_details=True))

    if not dry_run:
        html_msg = format_report_html(results, report_date=report_date)
        ok = send_telegram_message(html_msg)
        send_radar_charts(results, max_charts=1)
        return 0 if ok else 1
    return 0


def run_radar(dry_run: bool = False) -> int:
    """Run full pipeline: Screener -> CCASS -> CorpAction & SDI -> Chart Breakout/PNG -> Export/TG."""
    logger = logging.getLogger("HKSmallCapRadar")
    report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")
    logger.info("Starting HKSmallCapRadar full scan (%s)...", report_date)

    # Layer 1: Price & volume anomaly screener
    candidates = screen_small_caps()

    # Layer 2, 3, & 4: CCASS + HKEX Announcements + HKEX SDI + Chart Breakout/Plot
    results: List[Dict[str, Any]] = []
    excluded_count = 0
    kept_chart_files: List[str] = []

    if candidates:
        ccass_scraper = CCASSScraper()
        ann_scraper = HKEXAnnouncementScraper()
        sdi_scraper = HKEXSDIScraper()

        for idx, stock in enumerate(candidates, start=1):
            logger.info(
                "[%d/%d] Layer 2 CCASS: %s (%s) | RVOL=%.2fx, 20D_Range=%.1f%%",
                idx,
                len(candidates),
                stock.code,
                stock.name,
                stock.rvol,
                stock.range_20d_pct,
            )
            ccass: Optional[CCASSAnalysis] = None
            try:
                ccass = ccass_scraper.analyze_stock(stock.code)
            except Exception as exc:
                logger.warning("CCASS lookup failed for %s: %s", stock.code, exc)

            logger.info(
                "[%d/%d] Layer 3 CorpAction (24M) & SDI (30D): %s (%s)",
                idx,
                len(candidates),
                stock.code,
                stock.name,
            )
            corp_action, sdi = _run_layer3_for_stock(stock.code, ccass, ann_scraper, sdi_scraper)

            # Exclude serial diluters (past 24M consolidation + rights issue >= 2)
            if corp_action is not None and corp_action.status == STATUS_EXCLUDE_SERIAL_DILUTER:
                excluded_count += 1
                logger.info(
                    "EXCLUDED %s (%s): %s",
                    stock.code,
                    stock.name,
                    corp_action.summary,
                )
                continue

            # Layer 4: Breakout detection + dark K-line PNG chart generation
            logger.info("[%d/%d] Layer 4 Chart Breakout & Plot: %s (%s)", idx, len(candidates), stock.code, stock.name)
            chart: Optional[ChartAnalysis] = None
            try:
                chart = analyze_and_plot_chart(
                    stock.code,
                    rvol_override=stock.rvol,
                    price_override=stock.price,
                    pct_change_override=stock.change_pct,
                )
                if chart and chart.chart_path:
                    kept_chart_files.append(chart.chart_path.name)
            except Exception as exc:
                logger.warning("Chart analysis/plotting failed for %s: %s", stock.code, exc)

            tags = evaluate_signal_tags(ccass, corp_action, sdi, chart)
            results.append(
                {
                    "code": stock.code,
                    "name": stock.name or (ccass.stock_name if ccass else stock.code),
                    "price": stock.price,
                    "change_pct": stock.change_pct,
                    "rvol": stock.rvol,
                    "turnover": stock.turnover,
                    "range_20d_pct": stock.range_20d_pct,
                    "market_cap": stock.market_cap,
                    "ccass": ccass,
                    "corp_action": corp_action,
                    "sdi": sdi,
                    "chart": chart,
                    "tags": tags,
                }
            )

        results.sort(key=compute_rank_key, reverse=True)

    # Prune stale PNGs from previous runs so docs/charts/ never bloats the repository
    cleanup_old_charts(kept_chart_files)

    plain_report = format_report_plain(
        results,
        report_date=report_date,
        excluded_count=excluded_count,
    )
    print(plain_report)

    # Export static JSON for GitHub Pages Dashboard (also generated in --dry-run)
    export_dashboard_data(
        results=results,
        excluded_count=excluded_count,
        scan_date=report_date,
    )

    if dry_run:
        logger.info("Dry-run mode enabled; skipping Telegram notification.")
        return 0

    html_report = format_report_html(
        results,
        report_date=report_date,
        excluded_count=excluded_count,
    )
    ok = send_telegram_message(html_report)
    if ok and results:
        send_radar_charts(results, max_charts=config.MAX_TG_CHARTS)
    elif not ok:
        logger.warning(
            "Telegram notification failed, but dashboard JSON & charts were exported successfully; "
            "exiting 0 so GitHub Actions still commits and deploys docs/ updates."
        )
        print("::warning::Telegram notification failed; dashboard data & charts will still be committed.")
    return 0


def _make_synthetic_ohlcv(
    base_price: float,
    breakout: bool = True,
    seed: int = 42,
) -> pd.DataFrame:
    """Create a realistic 75-day synthetic OHLCV series for --mock-dashboard chart preview."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end=datetime.now(ZoneInfo(config.HK_TIMEZONE)).date(), periods=75)
    closes = np.full(75, base_price, dtype=float)
    for i in range(1, 74):
        drift = rng.normal(0.0, base_price * 0.012)
        closes[i] = np.clip(closes[i - 1] + drift, base_price * 0.91, base_price * 1.03)
    # Last bar: breakout above 20D box top or mild move inside box
    box_top = float(np.max(closes[-21:-1]) * 1.012)
    closes[-1] = box_top * 1.045 if breakout else base_price * 1.01
    opens = np.roll(closes, 1)
    opens[0] = base_price
    opens[-1] = box_top * 0.965 if breakout else base_price * 0.99
    highs = np.maximum(opens, closes) * (1.0 + rng.uniform(0.004, 0.018, size=75))
    lows = np.minimum(opens, closes) * (1.0 - rng.uniform(0.004, 0.018, size=75))
    vols = rng.integers(800_000, 2_500_000, size=75).astype(float)
    vols[-1] = float(np.mean(vols[-21:-1]) * (6.2 if breakout else 3.8))
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=dates,
    )


def run_mock_dashboard() -> int:
    """Generate 2 days of realistic sample JSON + dark K-line PNGs for Dashboard UI verification."""
    logger = logging.getLogger("HKSmallCapRadar")
    now_hk = datetime.now(ZoneInfo(config.HK_TIMEZONE))
    today_str = now_hk.strftime("%Y-%m-%d")
    prev_str = (now_hk - timedelta(days=1)).strftime("%Y-%m-%d")

    c_1419 = analyze_and_plot_chart("01419", rvol_override=6.42, hist=_make_synthetic_ohlcv(0.80, True, 11))
    c_8483 = analyze_and_plot_chart("08483", rvol_override=5.18, hist=_make_synthetic_ohlcv(0.41, True, 22))
    c_1909 = analyze_and_plot_chart("01909", rvol_override=3.85, hist=_make_synthetic_ohlcv(0.31, False, 33))
    kept = [c.chart_path.name for c in (c_1419, c_8483, c_1909) if c and c.chart_path]
    cleanup_old_charts(kept)

    prev_stocks = [
        {
            "ticker": "08483",
            "name": "名仕快相",
            "price": 0.415,
            "pct_change": 5.06,
            "rvol": 4.82,
            "turnover_m": 3.45,
            "range_20d_pct": 14.8,
            "market_cap_m": 332.0,
            "top5_pct": 85.80,
            "top10_pct": 91.94,
            "top5_delta_5d": 2.45,
            "ccass_total_delta_5d": 0.12,
            "top_buyer_broker": "致富證券有限公司 (B01584)",
            "corp_action_status": "NORMAL",
            "corp_action_summary": "正常（近24個月無合股/供股紀錄）",
            "sdi_status": "NONE",
            "sdi_summary": "近30日無異動",
            "chart_url": c_8483.chart_url if c_8483 else None,
            "resistance_20d": c_8483.resistance_20d if c_8483 else None,
            "breakout_pct": c_8483.breakout_pct if c_8483 else None,
            "is_box_breakout": False,
            "is_ma_breakout": False,
            "tags": ["🔥 高度歸邊", "📈 莊家收貨"],
            "priority_score": 50,
        },
    ]

    today_stocks = [
        {
            "ticker": "01419",
            "name": "盈健醫療",
            "price": c_1419.latest_close if c_1419 else 0.860,
            "pct_change": c_1419.pct_change if c_1419 else 7.50,
            "rvol": 6.42,
            "turnover_m": 5.82,
            "range_20d_pct": 16.4,
            "market_cap_m": 326.5,
            "top5_pct": 79.40,
            "top10_pct": 88.15,
            "top5_delta_5d": 3.65,
            "ccass_total_delta_5d": 3.40,
            "top_buyer_broker": "富途證券國際(香港)有限公司 (B01955)",
            "corp_action_status": "DRIED_UP_LAUNCH",
            "corp_action_summary": "⭐ 供乾起飛（供股完成於 2026/10/28，距今 57 日＋籌碼歸邊）",
            "sdi_status": "INSIDER_BUYING",
            "sdi_summary": "董事近30日增持 2 次（最新持股 64.20%，均價 $0.790）",
            "chart_url": c_1419.chart_url if c_1419 else None,
            "resistance_20d": c_1419.resistance_20d if c_1419 else None,
            "breakout_pct": c_1419.breakout_pct if c_1419 else None,
            "is_box_breakout": True,
            "is_ma_breakout": True,
            "tags": ["⭐ 供乾起飛", "💰 內部增持", "🚀 突破60日頂", "⚡ 一陽穿三線", "🔥 高度歸邊", "📈 莊家收貨"],
            "priority_score": 100,
        },
        {
            "ticker": "08483",
            "name": "名仕快相",
            "price": c_8483.latest_close if c_8483 else 0.440,
            "pct_change": c_8483.pct_change if c_8483 else 6.02,
            "rvol": 5.18,
            "turnover_m": 4.10,
            "range_20d_pct": 15.2,
            "market_cap_m": 352.0,
            "top5_pct": 86.10,
            "top10_pct": 92.10,
            "top5_delta_5d": 2.80,
            "ccass_total_delta_5d": 0.25,
            "top_buyer_broker": "致富證券有限公司 (B01584)",
            "corp_action_status": "NORMAL",
            "corp_action_summary": "正常（近24個月無合股/供股紀錄）",
            "sdi_status": "INSIDER_BUYING",
            "sdi_summary": "大股東近30日增持 1 次（最新持股 58.10%，均價 $0.410）",
            "chart_url": c_8483.chart_url if c_8483 else None,
            "resistance_20d": c_8483.resistance_20d if c_8483 else None,
            "breakout_pct": c_8483.breakout_pct if c_8483 else None,
            "is_box_breakout": True,
            "is_ma_breakout": False,
            "tags": ["💰 內部增持", "🚀 突破20日頂", "🔥 高度歸邊", "📈 莊家收貨"],
            "priority_score": 92,
        },
        {
            "ticker": "01909",
            "name": "火岩控股",
            "price": c_1909.latest_close if c_1909 else 0.310,
            "pct_change": c_1909.pct_change if c_1909 else 3.33,
            "rvol": 3.85,
            "turnover_m": 2.64,
            "range_20d_pct": 21.5,
            "market_cap_m": 598.0,
            "top5_pct": 61.20,
            "top10_pct": 74.50,
            "top5_delta_5d": -1.45,
            "ccass_total_delta_5d": 0.00,
            "top_buyer_broker": "中銀國際證券有限公司 (B01161)",
            "corp_action_status": "HIGH_RISK_ONGOING",
            "corp_action_summary": "🔴 供股進行中(高危)（最近公告 2026/12/15，尚未完成）",
            "sdi_status": "INSIDER_SELLING",
            "sdi_summary": "董事近30日減持 1 次（最新持股 28.40%，均價 $0.320）",
            "chart_url": c_1909.chart_url if c_1909 else None,
            "resistance_20d": c_1909.resistance_20d if c_1909 else None,
            "breakout_pct": c_1909.breakout_pct if c_1909 else None,
            "is_box_breakout": False,
            "is_ma_breakout": False,
            "tags": ["⚠️ 內部減持", "🔴 合供進行中(高危)"],
            "priority_score": 15,
        },
    ]

    export_dashboard_data(
        results=[],
        excluded_count=1,
        scan_date=prev_str,
        trigger_source="scheduled",
        pre_serialized_stocks=prev_stocks,
        updated_at_override=f"{prev_str} 20:32 HKT",
    )
    export_dashboard_data(
        results=[],
        excluded_count=2,
        scan_date=today_str,
        trigger_source="manual",
        pre_serialized_stocks=today_stocks,
        updated_at_override=now_hk.strftime("%Y-%m-%d %H:%M HKT"),
    )
    logger.info("Mock dashboard JSON + dark K-line charts generated for %s and %s.", prev_str, today_str)
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="HKSmallCapRadar: 港股細價股量價異動 + CCASS + 財技公告 + SDI + 圖表突破監測雷達",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只在終端機印出報告，不發送 Telegram 通知",
    )
    parser.add_argument(
        "--test-ticker",
        type=str,
        default=None,
        help="單獨測試指定港股代號的 CCASS、近 2 年合供財技、近 30 日 SDI 及圖表突破畫圖（例如 00124.HK）",
    )
    parser.add_argument(
        "--mock-dashboard",
        action="store_true",
        help="寫入 2 個交易日的示範 JSON 及深色 K 線圖至 docs/ 以測試靜態 Dashboard 版面與互動",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="輸出詳細除錯日誌",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging(verbose=args.verbose)

    if args.mock_dashboard:
        return run_mock_dashboard()
    if args.test_ticker:
        return run_test_ticker(args.test_ticker, dry_run=args.dry_run)
    return run_radar(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
