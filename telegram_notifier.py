"""Telegram notifier for HKSmallCapRadar reports."""

from __future__ import annotations

import html
import logging
import os
from datetime import datetime
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import requests

import config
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
        f"共篩選出 <b>{len(results)}</b> 隻目標細價股（量價 × CCASS × 財技 × 權益披露）：",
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

        corp_str = html.escape(_format_corp_action_line(item.get("corp_action")))
        sdi_str = html.escape(_format_sdi_line(item.get("sdi")))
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
        if item.get("rvol") is not None:
            lines.append(
                f"  量價指標   : RVOL {item['rvol']:.2f}x | 成交額 {_fmt_hkd(item['turnover'])} | 20日波幅 {item['range_20d_pct']:.1f}%"
            )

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

        corp: Optional[CorpActionAnalysis] = item.get("corp_action")
        sdi: Optional[SDIAnalysis] = item.get("sdi")
        lines.append(f"  📋 財技    : {_format_corp_action_line(corp)}")
        lines.append(f"  👤 權益披露: {_format_sdi_line(sdi)}")

        if show_details:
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


def send_telegram_message(
    html_text: str,
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
) -> bool:
    """Send an HTML-formatted message to Telegram Bot API."""
    token = (bot_token or os.getenv("TG_BOT_TOKEN") or config.TG_BOT_TOKEN).strip()
    target_chat_id = (chat_id or os.getenv("TG_CHAT_ID") or config.TG_CHAT_ID).strip()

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
            resp = requests.post(url, json=payload, timeout=20)
            resp.raise_for_status()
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
