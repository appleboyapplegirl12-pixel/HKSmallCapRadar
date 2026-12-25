"""Telegram notifier for HKSmallCapRadar reports and K-line breakout charts."""

from __future__ import annotations

import html
import logging
import os
import socket
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from zoneinfo import ZoneInfo

import requests
import urllib3.util.connection as urllib3_cn

import config
from chart_analyzer import ChartAnalysis
from hkex_announcements import CorpActionAnalysis
from hkex_sdi import SDI_INSIDER_BUYING, SDI_INSIDER_SELLING, SDIAnalysis

logger = logging.getLogger(__name__)


def _fmt_hkd(amount: float) -> str:
    """Format HKD amount into human-readable Chinese unit (萬 / 億)."""
    if amount >= 100_000_000:
        return f"{amount / 100_000_000:.2f}億"
    if amount >= 10_000:
        return f"{amount / 10_000:.0f}萬"
    return f"{amount:,.0f}"


def _fmt_signed_pct(value: float) -> str:
    sign = "+" if value > 0 else ""
    return f"{sign}{value:.2f}%"


def _format_corp_action_line(corp_action: Optional[CorpActionAnalysis]) -> str:
    if corp_action is None:
        return "暫時未能獲取"
    return corp_action.summary


def _format_sdi_line(sdi: Optional[SDIAnalysis]) -> str:
    if sdi is None:
        return "暫時未能獲取"
    if sdi.status == SDI_INSIDER_BUYING:
        return f"💰 內部增持｜{sdi.summary}"
    if sdi.status == SDI_INSIDER_SELLING:
        return f"⚠️ 內部減持｜{sdi.summary}"
    return "近30日無異動"


def _format_chart_line(chart: Optional[ChartAnalysis]) -> str:
    if chart is None:
        return "暫時未能獲取"
    parts: List[str] = []
    if chart.resistance_20d is not None:
        delta = f" ({_fmt_signed_pct(chart.breakout_pct)})" if chart.breakout_pct is not None else ""
        parts.append(f"20日箱頂 HK${chart.resistance_20d:.3f}{delta}")
    if chart.box_breakout_tag:
        parts.append(chart.box_breakout_tag)
    if chart.is_ma_breakout:
        parts.append("⚡ 一陽穿三線")
    elif chart.ma_spread_pct is not None:
        parts.append(f"均線距 {chart.ma_spread_pct:.1f}%")
    return "｜".join(parts) if parts else "未見突破訊號"


def format_report_html(
    results: List[Dict[str, Any]],
    report_date: Optional[str] = None,
    excluded_count: int = 0,
) -> str:
    """Format radar results into Telegram HTML message."""
    if not report_date:
        report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")

    header = f"🎯 <b>港股細價股莊家異動雷達 ({html.escape(report_date)})</b>"
    footer = f"\n\n<i>（已自動剔除 {excluded_count} 隻 2 年內頻繁合供老千股）</i>"

    if not results:
        return f"{header}\n\n今日無符合異動條件的細價股。{footer}"

    blocks: List[str] = [
        header,
        f"共篩選出 <b>{len(results)}</b> 隻目標細價股（量價 × CCASS × 財技 × 權益披露 × 圖表突破）：",
    ]

    for idx, item in enumerate(results, start=1):
        code = html.escape(str(item["code"]))
        name = html.escape(str(item.get("name") or code))
        price = item.get("price")
        change_pct = item.get("change_pct")
        rvol = item.get("rvol")
        turnover = item.get("turnover")
        range_20d = item.get("range_20d_pct")
        market_cap = item.get("market_cap")
        tags: List[str] = item.get("tags") or []

        default_tag = "👀 觀察名單（量價啟動）" if price is not None else "無觸發警示標籤"
        tag_line = " ".join(html.escape(t) for t in tags) if tags else default_tag

        lines = [f"\n<b>{idx}. {code}.HK {name}</b>"]
        lines.append(f"🏷 訊號：{tag_line}")

        if price is not None and change_pct is not None:
            mcap_str = f" | 市值：{_fmt_hkd(market_cap)}" if market_cap else ""
            lines.append(
                f"💰 現價：<b>HK${price:.3f}</b> ({_fmt_signed_pct(change_pct)}){mcap_str}"
            )
        if rvol is not None and turnover is not None and range_20d is not None:
            lines.append(
                f"📊 RVOL：<b>{rvol:.2f}x</b> | 成交額：{_fmt_hkd(turnover)} | 20日波幅：{range_20d:.1f}%"
            )

        ccass = item.get("ccass")
        if ccass is not None:
            buyer = html.escape(ccass.top_buyer_broker)
            buyer_delta = _fmt_signed_pct(ccass.top_buyer_delta_pct)
            lines.append(
                f"🏦 Top 5 / Top 10：<b>{ccass.top5_pct:.2f}%</b> / {ccass.top10_pct:.2f}% "
                f"(Top5 5日變化：<b>{_fmt_signed_pct(ccass.top5_delta_5d)}</b>)"
            )
            lines.append(
                f"📦 CCASS 總持股：{ccass.ccass_total_pct:.2f}% "
                f"(5日變化：<b>{_fmt_signed_pct(ccass.ccass_total_delta_5d)}</b>)"
            )
            lines.append(
                f"🛒 5日最大增持：{buyer} ({buyer_delta}, +{ccass.top_buyer_delta_shares:,} 股)"
            )
            lines.append(
                f"🗓 CCASS 對比日期：{ccass.prev_date.strftime('%Y/%m/%d')} → {ccass.latest_date.strftime('%Y/%m/%d')}"
            )
        else:
            lines.append("⚠️ CCASS 數據暫時未能獲取")

        chart_str = html.escape(_format_chart_line(item.get("chart")))
        corp_str = html.escape(_format_corp_action_line(item.get("corp_action")))
        sdi_str = html.escape(_format_sdi_line(item.get("sdi")))
        lines.append(f"📈 圖表：{chart_str}")
        lines.append(f"📋 財技：{corp_str}")
        lines.append(f"👤 權益披露：{sdi_str}")

        blocks.append("\n".join(lines))

    return "\n".join(blocks) + footer


def format_report_plain(
    results: List[Dict[str, Any]],
    report_date: Optional[str] = None,
    excluded_count: int = 0,
    show_details: bool = False,
) -> str:
    """Render a clean plain-text version of the report for terminal display."""
    if not report_date:
        report_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y-%m-%d")

    sep = "=" * 68
    header = f"🎯 港股細價股莊家異動雷達 ({report_date})"
    footer_note = f"（已自動剔除 {excluded_count} 隻 2 年內頻繁合供老千股）"

    if not results:
        return f"{sep}\n{header}\n{sep}\n今日無符合異動條件的細價股。\n{footer_note}\n{sep}"

    lines = [
        sep,
        header,
        f"共篩選出 {len(results)} 隻目標股票",
        sep,
    ]

    for idx, item in enumerate(results, start=1):
        code = item["code"]
        name = item.get("name") or code
        tags = item.get("tags") or []
        default_tag = "👀 觀察名單（量價啟動）" if item.get("price") is not None else "無觸發警示標籤"
        tag_line = " ".join(tags) if tags else default_tag

        lines.append(f"\n[{idx}] {code}.HK {name}")
        lines.append(f"  訊號標籤   : {tag_line}")

        if item.get("price") is not None and item.get("change_pct") is not None:
            mcap_str = f" | 市值 {_fmt_hkd(item['market_cap'])}" if item.get("market_cap") else ""
            lines.append(
                f"  現價/升幅  : HK${item['price']:.3f} ({_fmt_signed_pct(item['change_pct'])}){mcap_str}"
            )
        if item.get("rvol") is not None and item.get("turnover") is not None and item.get("range_20d_pct") is not None:
            lines.append(
                f"  量價指標   : RVOL {item['rvol']:.2f}x | 成交額 {_fmt_hkd(item['turnover'])} | 20日波幅 {item['range_20d_pct']:.1f}%"
            )
        elif item.get("rvol") is not None:
            lines.append(f"  量價指標   : RVOL {item['rvol']:.2f}x")

        ccass = item.get("ccass")
        if ccass is not None:
            lines.append(
                f"  集中度     : Top 5 {ccass.top5_pct:.2f}% | Top 10 {ccass.top10_pct:.2f}% "
                f"| Top 5 5日變化 {_fmt_signed_pct(ccass.top5_delta_5d)}"
            )
            lines.append(
                f"  CCASS總倉  : {ccass.ccass_total_pct:.2f}% "
                f"(5日變化 {_fmt_signed_pct(ccass.ccass_total_delta_5d)})"
            )
            lines.append(
                f"  最大增持   : {ccass.top_buyer_broker} "
                f"({_fmt_signed_pct(ccass.top_buyer_delta_pct)}, +{ccass.top_buyer_delta_shares:,} 股)"
            )
            lines.append(
                f"  對比日期   : {ccass.prev_date.strftime('%Y/%m/%d')} -> {ccass.latest_date.strftime('%Y/%m/%d')} "
                f"[來源: {ccass.source}]"
            )
        else:
            lines.append("  CCASS 數據 : 暫時未能獲取")

        chart: Optional[ChartAnalysis] = item.get("chart")
        corp: Optional[CorpActionAnalysis] = item.get("corp_action")
        sdi: Optional[SDIAnalysis] = item.get("sdi")
        lines.append(f"  📈 圖表突破: {_format_chart_line(chart)}")
        lines.append(f"  📋 財技    : {_format_corp_action_line(corp)}")
        lines.append(f"  👤 權益披露: {_format_sdi_line(sdi)}")

        if show_details:
            if chart is not None:
                r60_str = f"HK${chart.resistance_60d:.3f}" if chart.resistance_60d else "N/A"
                ma_str = (
                    f"MA5={chart.ma5:.3f}, MA10={chart.ma10:.3f}, MA20={chart.ma20:.3f} (距 {chart.ma_spread_pct:.2f}%)"
                    if None not in (chart.ma5, chart.ma10, chart.ma20, chart.ma_spread_pct)
                    else "N/A"
                )
                lines.append(
                    f"     └─ 圖表詳情: 60日箱頂={r60_str} | 箱體突破={chart.is_box_breakout} | "
                    f"一陽穿三線={chart.is_ma_breakout} | {ma_str}"
                )
                if chart.chart_path:
                    lines.append(f"        • 圖表檔案: {chart.chart_path}")
            if corp is not None:
                lines.append(
                    f"     └─ 財技判定: {corp.status} | 24M獨立事件={corp.total_events_2y} "
                    f"(合股 {corp.consolidation_count}, 供股 {corp.rights_issue_count}) [來源: {corp.source}]"
                )
                for ev in corp.events:
                    comp_txt = (
                        f"已完成({ev.completion_date.strftime('%Y/%m/%d')})"
                        if ev.has_completion and ev.completion_date
                        else ("有結果公告" if ev.has_completion else "未見完成公告")
                    )
                    lines.append(
                        f"        • [{ev.label_zh}] {ev.first_date.strftime('%Y/%m/%d')} ~ "
                        f"{ev.last_date.strftime('%Y/%m/%d')} ({ev.announcement_count} 份公告, {comp_txt})"
                    )
            if sdi is not None:
                lines.append(
                    f"     └─ SDI判定: {sdi.status} | 30D申報={len(sdi.records)} 筆 "
                    f"(場內增持 {sdi.buy_count}, 減持 {sdi.sell_count}) [來源: {sdi.source}]"
                )
                for rec in sdi.records[:8]:
                    dir_zh = {"BUY": "增持", "SELL": "減持"}.get(rec.direction, "其他")
                    px_str = f" @ {rec.currency} {rec.avg_price:.3f}" if rec.avg_price else ""
                    pct_str = f" -> {rec.post_pct:.2f}%" if rec.post_pct is not None else ""
                    lines.append(
                        f"        • {rec.event_date.strftime('%Y/%m/%d')} [{rec.role}] {rec.filer_name} "
                        f"| 代碼 {rec.event_code} ({dir_zh}) | {rec.shares:,} 股{px_str}{pct_str}"
                    )

    lines.append(f"\n{footer_note}")
    lines.append(sep)
    return "\n".join(lines)


def _split_message(text: str, max_len: int = config.TELEGRAM_MAX_MESSAGE_LEN) -> List[str]:
    """Split a long Telegram message cleanly along paragraph/line boundaries."""
    if len(text) <= max_len:
        return [text]

    chunks: List[str] = []
    current = ""
    for para in text.split("\n\n"):
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(para) <= max_len:
                current = para
            else:
                buf = ""
                for line in para.splitlines():
                    cand_line = f"{buf}\n{line}" if buf else line
                    if len(cand_line) <= max_len:
                        buf = cand_line
                    else:
                        if buf:
                            chunks.append(buf)
                        buf = line[:max_len]
                current = buf
    if current:
        chunks.append(current)
    return chunks


def _resolve_credentials(
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> tuple[str, str]:
    token = (bot_token or os.getenv("TG_BOT_TOKEN") or config.TG_BOT_TOKEN).strip()
    target_chat_id = (chat_id or os.getenv("TG_CHAT_ID") or config.TG_CHAT_ID).strip()
    return token, target_chat_id


@contextmanager
def _force_ipv4() -> Iterator[None]:
    """Temporarily force IPv4 DNS resolution to prevent IPv6 Errno 101 on GitHub Actions."""
    orig_fn = urllib3_cn.allowed_gai_family
    urllib3_cn.allowed_gai_family = lambda: socket.AF_INET
    try:
        yield
    finally:
        urllib3_cn.allowed_gai_family = orig_fn


def _post_with_retry(
    url: str,
    *,
    json_payload: Optional[Dict[str, Any]] = None,
    data_payload: Optional[Dict[str, Any]] = None,
    files_payload: Optional[Dict[str, Any]] = None,
    timeout: int = 25,
    max_attempts: int = 3,
) -> requests.Response:
    """POST to Telegram Bot API over IPv4 with retry and exponential backoff."""
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            with _force_ipv4():
                resp = requests.post(
                    url,
                    json=json_payload,
                    data=data_payload,
                    files=files_payload,
                    timeout=timeout,
                )
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts:
                wait_sec = 2.0 * attempt
                logger.warning(
                    "Telegram request attempt %d/%d failed (%s); retrying in %.1fs...",
                    attempt,
                    max_attempts,
                    exc,
                    wait_sec,
                )
                time.sleep(wait_sec)
    assert last_exc is not None
    raise last_exc


def send_telegram_message(
    html_text: str,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> bool:
    """Send an HTML-formatted message to Telegram Bot API (IPv4 + retries)."""
    token, target_chat_id = _resolve_credentials(bot_token, chat_id)
    if not token or not target_chat_id:
        logger.error("Missing TG_BOT_TOKEN or TG_CHAT_ID environment variable; cannot send Telegram message.")
        return False

    url = f"{config.TELEGRAM_API_BASE}/bot{token}/sendMessage"
    chunks = _split_message(html_text)
    all_ok = True

    for i, chunk in enumerate(chunks, start=1):
        payload = {
            "chat_id": target_chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        try:
            resp = _post_with_retry(url, json_payload=payload, timeout=25)
            data = resp.json()
            if not data.get("ok"):
                logger.error("Telegram API returned error on chunk %d/%d: %s", i, len(chunks), data)
                all_ok = False
            else:
                logger.info("Sent Telegram message chunk %d/%d successfully.", i, len(chunks))
        except Exception as exc:
            logger.error("Failed to send Telegram message chunk %d/%d: %s", i, len(chunks), exc)
            all_ok = False

    return all_ok


def send_telegram_photo(
    photo_path: Path,
    caption_html: str,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> bool:
    """Upload and send a PNG chart image with HTML caption via Telegram sendPhoto (IPv4 + retries)."""
    token, target_chat_id = _resolve_credentials(bot_token, chat_id)
    if not token or not target_chat_id:
        logger.error("Missing TG_BOT_TOKEN or TG_CHAT_ID; cannot send Telegram photo.")
        return False

    if not photo_path.exists():
        logger.warning("Chart image not found for Telegram sendPhoto: %s", photo_path)
        return False

    url = f"{config.TELEGRAM_API_BASE}/bot{token}/sendPhoto"
    safe_caption = caption_html[:1020]
    photo_bytes = photo_path.read_bytes()
    try:
        resp = _post_with_retry(
            url,
            data_payload={
                "chat_id": target_chat_id,
                "caption": safe_caption,
                "parse_mode": "HTML",
            },
            files_payload={"photo": (photo_path.name, photo_bytes, "image/png")},
            timeout=30,
        )
        data = resp.json()
        if not data.get("ok"):
            logger.error("Telegram sendPhoto failed for %s: %s", photo_path.name, data)
            return False
        logger.info("Sent Telegram chart photo: %s", photo_path.name)
        return True
    except Exception as exc:
        logger.error("Failed to send Telegram photo %s: %s", photo_path.name, exc)
        return False


def send_radar_charts(
    results: List[Dict[str, Any]],
    max_charts: int = config.MAX_TG_CHARTS,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> int:
    """Send dark K-line breakout charts for the top `max_charts` shortlisted stocks."""
    sent = 0
    for item in results[:max_charts]:
        chart: Optional[ChartAnalysis] = item.get("chart")
        if chart is None or chart.chart_path is None or not chart.chart_path.exists():
            continue

        code = html.escape(str(item["code"]))
        name = html.escape(str(item.get("name") or code))
        price = item.get("price")
        change_pct = item.get("change_pct")
        rvol = item.get("rvol")
        tags = item.get("tags") or []
        ccass = item.get("ccass")

        tag_line = " ".join(html.escape(t) for t in tags) if tags else "👀 觀察名單"
        price_line = (
            f"💰 現價：<b>HK${price:.3f}</b> ({_fmt_signed_pct(change_pct)})"
            if price is not None and change_pct is not None
            else ""
        )
        rvol_str = f"📊 RVOL：<b>{rvol:.2f}x</b>" if rvol is not None else ""
        ccass_str = (
            f"🏦 CCASS Top 5：<b>{ccass.top5_pct:.2f}%</b> (5日 {_fmt_signed_pct(ccass.top5_delta_5d)})"
            if ccass is not None
            else "🏦 CCASS Top 5：--"
        )
        res_str = (
            f"📐 20日箱頂：HK${chart.resistance_20d:.3f} ({_fmt_signed_pct(chart.breakout_pct)})"
            if chart.resistance_20d is not None and chart.breakout_pct is not None
            else ""
        )

        caption_lines = [f"📈 <b>{code}.HK {name}</b>", f"🏷 {tag_line}"]
        if price_line:
            caption_lines.append(price_line)
        metric_pair = " | ".join(p for p in (rvol_str, ccass_str) if p)
        if metric_pair:
            caption_lines.append(metric_pair)
        if res_str:
            caption_lines.append(res_str)

        if send_telegram_photo(chart.chart_path, "\n".join(caption_lines), bot_token=bot_token, chat_id=chat_id):
            sent += 1

    return sent
