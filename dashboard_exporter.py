"""Export daily HKSmallCapRadar results to static JSON files for GitHub Pages Dashboard."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import config
from ccass_scraper import CCASSAnalysis
from chart_analyzer import ChartAnalysis
from hkex_announcements import (
    STATUS_DRIED_UP_LAUNCH,
    STATUS_HIGH_RISK_ONGOING,
    STATUS_NORMAL,
    CorpActionAnalysis,
)
from hkex_sdi import (
    SDI_INSIDER_BUYING,
    SDI_INSIDER_SELLING,
    SDI_NONE,
    SDIAnalysis,
)

logger = logging.getLogger(__name__)


def resolve_trigger_source(raw_source: Optional[str] = None) -> str:
    """Normalize GitHub Actions event name / CLI trigger into 'scheduled' or 'manual'."""
    val = (raw_source if raw_source is not None else os.getenv("TRIGGER_SOURCE", "")).strip().lower()
    if val in ("schedule", "scheduled", "cron"):
        return "scheduled"
    return "manual"


def compute_priority_score(item: Dict[str, Any]) -> int:
    """Compute a 0-100 priority score aligned with chip/corp-action + chart breakout tiers."""
    corp: Optional[CorpActionAnalysis] = item.get("corp_action")
    sdi: Optional[SDIAnalysis] = item.get("sdi")
    ccass: Optional[CCASSAnalysis] = item.get("ccass")
    chart: Optional[ChartAnalysis] = item.get("chart")
    tags: List[str] = item.get("tags") or []

    is_dried_up = (corp is not None and corp.status == STATUS_DRIED_UP_LAUNCH) or ("⭐ 供乾起飛" in tags)
    is_ongoing_risk = (corp is not None and corp.status == STATUS_HIGH_RISK_ONGOING) or ("🔴 合供進行中(高危)" in tags)
    is_buying = (sdi is not None and sdi.status == SDI_INSIDER_BUYING) or ("💰 內部增持" in tags)
    is_selling = (sdi is not None and sdi.status == SDI_INSIDER_SELLING) or ("⚠️ 內部減持" in tags)
    has_high_conc = ("🔥 高度歸邊" in tags) or ("📈 莊家收貨" in tags)
    has_chip_signal = is_dried_up or is_buying or has_high_conc
    has_chart_breakout = (
        (chart is not None and (chart.is_box_breakout or chart.is_ma_breakout))
        or any(("突破" in t or "一陽穿三線" in t) for t in tags)
    )

    if is_selling or is_ongoing_risk:
        base = 15
    elif is_dried_up and is_buying and has_chart_breakout:
        base = 95
    elif has_chip_signal and has_chart_breakout:
        base = 85
    elif is_dried_up and is_buying:
        base = 78
    elif is_dried_up or is_buying or has_chart_breakout:
        base = 65
    else:
        base = 40

    bonus = 0
    if "🚀 突破60日頂" in tags:
        bonus += 5
    elif "🚀 突破20日頂" in tags:
        bonus += 3
    if "⚡ 一陽穿三線" in tags:
        bonus += 2
    if "🔥 高度歸邊" in tags:
        bonus += 3
    if "📈 莊家收貨" in tags:
        bonus += 2
    if ccass is not None and ccass.top5_delta_5d > 0:
        bonus += min(3, int(ccass.top5_delta_5d))

    return min(100, base + bonus)


def serialize_stock_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Convert an internal radar result dict into the dashboard JSON stock schema."""
    ccass: Optional[CCASSAnalysis] = item.get("ccass")
    corp: Optional[CorpActionAnalysis] = item.get("corp_action")
    sdi: Optional[SDIAnalysis] = item.get("sdi")
    chart: Optional[ChartAnalysis] = item.get("chart")

    turnover_hkd = float(item.get("turnover") or 0.0)
    mcap_hkd = float(item.get("market_cap") or 0.0)

    corp_status = corp.status if corp is not None else STATUS_NORMAL
    corp_summary = corp.summary if corp is not None else "暫時未能獲取"

    sdi_status = sdi.status if sdi is not None else SDI_NONE
    sdi_summary = sdi.summary if sdi is not None else "近30日無異動"

    return {
        "ticker": str(item.get("code", "")),
        "name": str(item.get("name") or item.get("code", "")),
        "price": round(float(item.get("price") or 0.0), 3),
        "pct_change": round(float(item.get("change_pct") or 0.0), 2),
        "rvol": round(float(item.get("rvol") or 0.0), 2),
        "turnover_m": round(turnover_hkd / 1_000_000.0, 2),
        "range_20d_pct": round(float(item.get("range_20d_pct") or 0.0), 2),
        "market_cap_m": round(mcap_hkd / 1_000_000.0, 2),
        "top5_pct": round(ccass.top5_pct, 2) if ccass is not None else None,
        "top10_pct": round(ccass.top10_pct, 2) if ccass is not None else None,
        "top5_delta_5d": round(ccass.top5_delta_5d, 2) if ccass is not None else None,
        "ccass_total_delta_5d": round(ccass.ccass_total_delta_5d, 2) if ccass is not None else None,
        "top_buyer_broker": ccass.top_buyer_broker if ccass is not None else "無數據",
        "corp_action_status": corp_status,
        "corp_action_summary": corp_summary,
        "sdi_status": sdi_status,
        "sdi_summary": sdi_summary,
        "chart_url": chart.chart_url if chart is not None else None,
        "resistance_20d": chart.resistance_20d if chart is not None else None,
        "breakout_pct": chart.breakout_pct if chart is not None else None,
        "is_box_breakout": bool(chart.is_box_breakout) if chart is not None else False,
        "is_ma_breakout": bool(chart.is_ma_breakout) if chart is not None else False,
        "tags": list(item.get("tags") or []),
        "priority_score": compute_priority_score(item),
    }


def _count_gold_signals(stocks: List[Dict[str, Any]]) -> int:
    """Count stocks triggering both ⭐ 供乾起飛 and 💰 內部增持 without risk warnings."""
    count = 0
    for s in stocks:
        tags = set(s.get("tags") or [])
        has_risk = ("🔴 合供進行中(高危)" in tags) or ("⚠️ 內部減持" in tags)
        if ("⭐ 供乾起飛" in tags) and ("💰 內部增持" in tags) and not has_risk:
            count += 1
    return count


def _load_history(history_path: Path) -> Dict[str, Any]:
    if not history_path.exists():
        return {}
    try:
        data = json.loads(history_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logger.warning("Failed to parse existing %s (%s); starting fresh.", history_path, exc)
    return {}


def export_dashboard_data(
    results: List[Dict[str, Any]],
    excluded_count: int = 0,
    scan_date: Optional[str] = None,
    trigger_source: Optional[str] = None,
    data_dir: Path = config.DASHBOARD_DATA_DIR,
    max_history_days: int = config.DASHBOARD_HISTORY_DAYS,
    pre_serialized_stocks: Optional[List[Dict[str, Any]]] = None,
    updated_at_override: Optional[str] = None,
) -> tuple[Path, Path]:
    """Write latest.json and update 60-day rolling history.json under docs/data/."""
    now_hk = datetime.now(ZoneInfo(config.HK_TIMEZONE))
    effective_scan_date = scan_date or now_hk.strftime("%Y-%m-%d")
    updated_at = updated_at_override or now_hk.strftime("%Y-%m-%d %H:%M HKT")
    source_label = resolve_trigger_source(trigger_source)

    stocks = (
        pre_serialized_stocks
        if pre_serialized_stocks is not None
        else [serialize_stock_item(item) for item in results]
    )

    payload: Dict[str, Any] = {
        "updated_at": updated_at,
        "scan_date": effective_scan_date,
        "trigger_source": source_label,
        "summary": {
            "total_stocks": len(stocks),
            "gold_signals": _count_gold_signals(stocks),
            "excluded_diluters": int(excluded_count),
        },
        "stocks": stocks,
    }

    data_dir.mkdir(parents=True, exist_ok=True)
    latest_path = data_dir / "latest.json"
    history_path = data_dir / "history.json"

    latest_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    history = _load_history(history_path)
    history[effective_scan_date] = payload

    sorted_dates = sorted(history.keys(), reverse=True)[:max_history_days]
    trimmed_history = {d: history[d] for d in sorted_dates}

    history_path.write_text(
        json.dumps(trimmed_history, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    logger.info(
        "Exported dashboard data: %s (%d stocks) & %s (%d days retained).",
        latest_path,
        len(stocks),
        history_path,
        len(trimmed_history),
    )
    return latest_path, history_path
