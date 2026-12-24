"""Main entrypoint for HKSmallCapRadar (4-layer pipeline)."""

from __future__ import annotations

import argparse
import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import config
from ccass_scraper import CCASSAnalysis, CCASSScraper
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
) -> List[str]:
    """Generate ordered alert tags combining Corp Action, SDI, and CCASS signals."""
    tags: List[str] = []

    if corp_action is not None:
        if corp_action.status == STATUS_DRIED_UP_LAUNCH:
            tags.append("⭐ 供乾起飛")
        elif corp_action.status == STATUS_EXCLUDE_SERIAL_DILUTER:
            tags.append("⚫ 慣性合供老千股")

    if sdi is not None and sdi.status == SDI_INSIDER_BUYING:
        tags.append("💰 內部增持")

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
    """Compute sorting key (descending) according to report priority tiers.

    Priority tiers (high -> low):
      4: ⭐ 供乾起飛 + 💰 內部增持 (gold signal, no risk warnings)
      3: ⭐ 供乾起飛 OR 💰 內部增持 (no risk warnings)
      2: 一般 CCASS 歸邊異動股
      1: 帶有 ⚠️ 內部減持 或 🔴 合供進行中(高危) 的警示股（排在最底）
    """
    corp: Optional[CorpActionAnalysis] = item.get("corp_action")
    sdi: Optional[SDIAnalysis] = item.get("sdi")
    ccass: Optional[CCASSAnalysis] = item.get("ccass")

    is_dried_up = corp is not None and corp.status == STATUS_DRIED_UP_LAUNCH
    is_ongoing_risk = corp is not None and corp.status == STATUS_HIGH_RISK_ONGOING
    is_buying = sdi is not None and sdi.status == SDI_INSIDER_BUYING
    is_selling = sdi is not None and sdi.status == SDI_INSIDER_SELLING

    if is_selling or is_ongoing_risk:
        tier = 1
    elif is_dried_up and is_buying:
        tier = 4
    elif is_dried_up or is_buying:
        tier = 3
    else:
        tier = 2

    ccass_tag_cnt = sum(
        1
        for t in (item.get("tags") or [])
        if t in ("🔥 高度歸邊", "📈 莊家收貨", "🏦 實物入倉異動")
    )
    top5_delta = ccass.top5_delta_5d if ccass else -999.0
    rvol = float(item.get("rvol") or 0.0)
    return (tier, ccass_tag_cnt, top5_delta, rvol)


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
    """Test CCASS, 24-month Corp Action, and 30-day SDI logic on a single HK ticker."""
    logger = logging.getLogger("HKSmallCapRadar")
    code = normalize_hk_code(ticker)
    logger.info("Running single-ticker full diagnostic test (CCASS + CorpAction + SDI) for %s ...", code)

    ccass_scraper = CCASSScraper()
    ann_scraper = HKEXAnnouncementScraper()
    sdi_scraper = HKEXSDIScraper()

    ccass = ccass_scraper.analyze_stock(code)
    if ccass is None:
        logger.warning("No recent CCASS data retrieved for %s; continuing with CorpAction & SDI.", code)

    corp_action, sdi = _run_layer3_for_stock(code, ccass, ann_scraper, sdi_scraper)
    tags = evaluate_signal_tags(ccass, corp_action, sdi)

    stock_name = ccass.stock_name if ccass else code
    results = [
        {
            "code": code,
            "name": stock_name,
            "price": None,
            "change_pct": None,
            "rvol": None,
            "turnover": None,
            "range_20d_pct": None,
            "market_cap": None,
            "ccass": ccass,
            "corp_action": corp_action,
            "sdi": sdi,
            "tags": tags,
        }
    ]

    report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")
    print(format_report_plain(results, report_date=report_date, show_details=True))

    if not dry_run:
        html_msg = format_report_html(results, report_date=report_date)
        ok = send_telegram_message(html_msg)
        return 0 if ok else 1
    return 0


def run_radar(dry_run: bool = False) -> int:
    """Run full 4-layer pipeline: Screener -> CCASS -> CorpAction & SDI -> Report."""
    logger = logging.getLogger("HKSmallCapRadar")
    report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")
    logger.info("Starting HKSmallCapRadar full 4-layer scan (%s)...", report_date)

    # Layer 1: Price & volume anomaly screener
    candidates = screen_small_caps()

    # Layer 2 & Layer 3: CCASS + HKEX Announcements + HKEX SDI
    results: List[Dict[str, Any]] = []
    excluded_count = 0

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

            tags = evaluate_signal_tags(ccass, corp_action, sdi)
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
                    "tags": tags,
                }
            )

        results.sort(key=compute_rank_key, reverse=True)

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
    return 0 if ok else 1


def run_mock_dashboard() -> int:
    """Generate 2 days of realistic sample JSON data for Dashboard UI verification."""
    logger = logging.getLogger("HKSmallCapRadar")
    now_hk = datetime.now(ZoneInfo(config.HK_TIMEZONE))
    today_str = now_hk.strftime("%Y-%m-%d")
    prev_str = (now_hk - timedelta(days=1)).strftime("%Y-%m-%d")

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
            "tags": ["🔥 高度歸邊", "📈 莊家收貨"],
            "priority_score": 50,
        },
        {
            "ticker": "00124",
            "name": "粵海置地",
            "price": 0.260,
            "pct_change": 4.00,
            "rvol": 3.65,
            "turnover_m": 2.18,
            "range_20d_pct": 18.6,
            "market_cap_m": 445.0,
            "top5_pct": 23.21,
            "top10_pct": 32.15,
            "top5_delta_5d": 0.14,
            "ccass_total_delta_5d": 0.00,
            "top_buyer_broker": "香港上海匯豐銀行有限公司 (C00019)",
            "corp_action_status": "NORMAL",
            "corp_action_summary": "正常（近24個月無合股/供股紀錄）",
            "sdi_status": "NONE",
            "sdi_summary": "近30日無異動",
            "tags": [],
            "priority_score": 40,
        },
    ]

    today_stocks = [
        {
            "ticker": "01419",
            "name": "盈健醫療",
            "price": 0.860,
            "pct_change": 7.50,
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
            "tags": ["⭐ 供乾起飛", "💰 內部增持", "🔥 高度歸邊", "📈 莊家收貨", "🏦 實物入倉異動"],
            "priority_score": 100,
        },
        {
            "ticker": "08483",
            "name": "名仕快相",
            "price": 0.440,
            "pct_change": 6.02,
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
            "tags": ["💰 內部增持", "🔥 高度歸邊", "📈 莊家收貨"],
            "priority_score": 80,
        },
        {
            "ticker": "01909",
            "name": "火岩控股",
            "price": 0.310,
            "pct_change": 3.33,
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
    logger.info("Mock dashboard JSON generated for %s and %s.", prev_str, today_str)
    return 0


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="HKSmallCapRadar: 港股細價股量價異動 + CCASS + 財技公告 + SDI 權益披露監測雷達",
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
        help="單獨測試指定港股代號的 CCASS、近 2 年合供財技及近 30 日 SDI 邏輯（例如 00700）",
    )
    parser.add_argument(
        "--mock-dashboard",
        action="store_true",
        help="寫入 2 個交易日的示範 JSON 至 docs/data/ 以測試靜態 Dashboard 版面與互動",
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
