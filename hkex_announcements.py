"""Layer 3A: HKEXnews Corporate Actions (Share Consolidation & Rights Issue) Filter."""

from __future__ import annotations

import json
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import config
from ccass_scraper import CCASSAnalysis
from market_screener import normalize_hk_code

logger = logging.getLogger(__name__)

# Status constants
STATUS_EXCLUDE_SERIAL_DILUTER = "EXCLUDE_SERIAL_DILUTER"
STATUS_HIGH_RISK_ONGOING = "HIGH_RISK_ONGOING"
STATUS_DRIED_UP_LAUNCH = "DRIED_UP_LAUNCH"
STATUS_NORMAL = "NORMAL"

# Event type constants
EVENT_CONSOLIDATION = "CONSOLIDATION"
EVENT_RIGHTS_ISSUE = "RIGHTS_ISSUE"

# Keywords (Traditional Chinese, Simplified Chinese fallback, and English)
CONSOLIDATION_KEYWORDS = (
    "股份合併",
    "股份合并",
    "合股",
    "share consolidation",
)

RIGHTS_ISSUE_KEYWORDS = (
    "供股",
    "公開發售",
    "公开发售",
    "rights issue",
    "open offer",
)

COMPLETION_KEYWORDS = (
    "供股結果",
    "供股结果",
    "結果",
    "结果",
    "生效",
    "完成",
    "results of rights issue",
    "effective date",
    "completion",
)


@dataclass
class AnnouncementRecord:
    """Single corporate-action announcement fetched from HKEXnews."""

    pub_date: date
    title: str
    event_type: str       # EVENT_CONSOLIDATION or EVENT_RIGHTS_ISSUE
    is_completion: bool
    doc_link: str = ""


@dataclass
class CorpActionEvent:
    """Deduplicated corporate-action event (announcements within 60 days merged)."""

    event_type: str                 # EVENT_CONSOLIDATION or EVENT_RIGHTS_ISSUE
    first_date: date
    last_date: date
    has_completion: bool
    completion_date: Optional[date] = None
    announcement_count: int = 1
    sample_titles: List[str] = field(default_factory=list)

    @property
    def label_zh(self) -> str:
        return "合股" if self.event_type == EVENT_CONSOLIDATION else "供股"


@dataclass
class CorpActionAnalysis:
    """24-month corporate action summary and classification for a single HK stock."""

    stock_code: str
    status: str                                    # EXCLUDE_SERIAL_DILUTER / HIGH_RISK_ONGOING / DRIED_UP_LAUNCH / NORMAL
    events: List[CorpActionEvent] = field(default_factory=list)
    total_events_2y: int = 0
    consolidation_count: int = 0
    rights_issue_count: int = 0
    latest_event_date: Optional[date] = None
    latest_completion_date: Optional[date] = None
    days_since_latest_completion: Optional[int] = None
    summary: str = "近24個月無合股/供股紀錄"
    source: str = "requests"


def _clean_html_text(text: str) -> str:
    """Strip simple HTML tags like <br/> and normalize whitespace."""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_hkex_date(date_str: str) -> Optional[date]:
    """Parse HKEXnews DATE_TIME strings such as '18/12/2026 19:43' or '2026/12/18'."""
    if not date_str:
        return None
    s = date_str.strip()
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", s)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            return None
    m2 = re.search(r"(\d{4})[-/](\d{2})[-/](\d{2})", s)
    if m2:
        try:
            return date(int(m2.group(1)), int(m2.group(2)), int(m2.group(3)))
        except ValueError:
            return None
    return None


def _classify_announcement_title(title: str, long_text: str = "") -> List[Tuple[str, bool]]:
    """Return matched (event_type, is_completion) pairs for an announcement.

    An announcement may mention both share consolidation and rights issue in the
    same title (e.g. '建議股份合併及供股'); in that case both types are recorded.
    """
    combined = f"{title} {long_text}".strip()
    lower = combined.lower()

    is_consolidation = any(kw in lower for kw in CONSOLIDATION_KEYWORDS)
    is_rights = any(kw in lower for kw in RIGHTS_ISSUE_KEYWORDS)

    if not is_consolidation and not is_rights:
        return []

    is_completion = any(kw in lower for kw in COMPLETION_KEYWORDS)
    matched: List[Tuple[str, bool]] = []
    if is_consolidation:
        matched.append((EVENT_CONSOLIDATION, is_completion))
    if is_rights:
        matched.append((EVENT_RIGHTS_ISSUE, is_completion))
    return matched


def deduplicate_events(
    records: List[AnnouncementRecord],
    merge_days: int = config.EVENT_MERGE_DAYS,
) -> List[CorpActionEvent]:
    """Merge same-type announcements spaced within `merge_days` into single events."""
    events: List[CorpActionEvent] = []

    for event_type in (EVENT_CONSOLIDATION, EVENT_RIGHTS_ISSUE):
        typed = [r for r in records if r.event_type == event_type]
        if not typed:
            continue
        typed.sort(key=lambda r: r.pub_date)

        cur_first = typed[0].pub_date
        cur_last = typed[0].pub_date
        cur_has_comp = typed[0].is_completion
        cur_comp_date = typed[0].pub_date if typed[0].is_completion else None
        cur_count = 1
        cur_titles = [typed[0].title]

        for rec in typed[1:]:
            if (rec.pub_date - cur_last).days <= merge_days:
                cur_last = max(cur_last, rec.pub_date)
                if rec.is_completion:
                    cur_has_comp = True
                    cur_comp_date = max(cur_comp_date, rec.pub_date) if cur_comp_date else rec.pub_date
                cur_count += 1
                if len(cur_titles) < 3 and rec.title not in cur_titles:
                    cur_titles.append(rec.title)
            else:
                events.append(
                    CorpActionEvent(
                        event_type=event_type,
                        first_date=cur_first,
                        last_date=cur_last,
                        has_completion=cur_has_comp,
                        completion_date=cur_comp_date,
                        announcement_count=cur_count,
                        sample_titles=cur_titles,
                    )
                )
                cur_first = rec.pub_date
                cur_last = rec.pub_date
                cur_has_comp = rec.is_completion
                cur_comp_date = rec.pub_date if rec.is_completion else None
                cur_count = 1
                cur_titles = [rec.title]

        events.append(
            CorpActionEvent(
                event_type=event_type,
                first_date=cur_first,
                last_date=cur_last,
                has_completion=cur_has_comp,
                completion_date=cur_comp_date,
                announcement_count=cur_count,
                sample_titles=cur_titles,
            )
        )

    events.sort(key=lambda e: e.last_date, reverse=True)
    return events


def evaluate_corp_action_status(
    stock_code: str,
    events: List[CorpActionEvent],
    ccass: Optional[CCASSAnalysis] = None,
    reference_date: Optional[date] = None,
    source: str = "requests",
) -> CorpActionAnalysis:
    """Classify a stock's 24-month corporate action status from deduplicated events."""
    if reference_date is None:
        reference_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).date()

    consol_cnt = sum(1 for e in events if e.event_type == EVENT_CONSOLIDATION)
    rights_cnt = sum(1 for e in events if e.event_type == EVENT_RIGHTS_ISSUE)
    total_events = len(events)

    latest_event = events[0] if events else None
    latest_event_date = latest_event.last_date if latest_event else None

    completed_events = [e for e in events if e.has_completion]
    completed_events.sort(key=lambda e: e.completion_date or e.last_date, reverse=True)
    latest_completion_date: Optional[date] = None
    days_since_completion: Optional[int] = None
    if completed_events:
        latest_completion_date = completed_events[0].completion_date or completed_events[0].last_date
        days_since_completion = (reference_date - latest_completion_date).days

    # 1. Serial diluter check: >= 2 independent events in past 24 months
    if total_events >= config.MAX_CORP_ACTIONS_2Y:
        status = STATUS_EXCLUDE_SERIAL_DILUTER
        summary = (
            f"⚫ 慣性合供老千股（近24個月合股 {consol_cnt} 次、供股 {rights_cnt} 次，"
            f"最近：{latest_event_date.strftime('%Y/%m/%d') if latest_event_date else 'N/A'}）"
        )
        return CorpActionAnalysis(
            stock_code=stock_code,
            status=status,
            events=events,
            total_events_2y=total_events,
            consolidation_count=consol_cnt,
            rights_issue_count=rights_cnt,
            latest_event_date=latest_event_date,
            latest_completion_date=latest_completion_date,
            days_since_latest_completion=days_since_completion,
            summary=summary,
            source=source,
        )

    # 2. High-risk ongoing: event within last 30 days with NO completion/result notice
    ongoing_events = [
        e
        for e in events
        if (reference_date - e.last_date).days <= config.ONGOING_WINDOW_DAYS and not e.has_completion
    ]
    if ongoing_events:
        ev = ongoing_events[0]
        status = STATUS_HIGH_RISK_ONGOING
        summary = f"🔴 {ev.label_zh}進行中(高危)（最近公告 {ev.last_date.strftime('%Y/%m/%d')}，尚未完成）"
        return CorpActionAnalysis(
            stock_code=stock_code,
            status=status,
            events=events,
            total_events_2y=total_events,
            consolidation_count=consol_cnt,
            rights_issue_count=rights_cnt,
            latest_event_date=latest_event_date,
            latest_completion_date=latest_completion_date,
            days_since_latest_completion=days_since_completion,
            summary=summary,
            source=source,
        )

    # 3. Dried-up launch: <= 1 event in 2 years + latest completion 30-90 days ago + CCASS concentrated
    ccass_concentrated = False
    if ccass is not None:
        ccass_concentrated = (
            ccass.top5_pct >= config.TAG_HIGH_CONCENTRATION_PCT
            or ccass.top5_delta_5d >= config.TAG_ACCUMULATION_DELTA_PCT
        )

    if (
        total_events <= 1
        and latest_completion_date is not None
        and days_since_completion is not None
        and config.LAUNCH_MIN_DAYS <= days_since_completion <= config.LAUNCH_MAX_DAYS
        and ccass_concentrated
    ):
        ev = completed_events[0]
        status = STATUS_DRIED_UP_LAUNCH
        summary = (
            f"⭐ 供乾起飛（{ev.label_zh}完成於 {latest_completion_date.strftime('%Y/%m/%d')}，"
            f"距今 {days_since_completion} 日＋籌碼歸邊）"
        )
        return CorpActionAnalysis(
            stock_code=stock_code,
            status=status,
            events=events,
            total_events_2y=total_events,
            consolidation_count=consol_cnt,
            rights_issue_count=rights_cnt,
            latest_event_date=latest_event_date,
            latest_completion_date=latest_completion_date,
            days_since_latest_completion=days_since_completion,
            summary=summary,
            source=source,
        )

    # 4. Normal
    status = STATUS_NORMAL
    if latest_event is not None:
        comp_str = (
            f"已完成于 {latest_completion_date.strftime('%Y/%m/%d')}"
            if latest_completion_date
            else f"最後公告 {latest_event.last_date.strftime('%Y/%m/%d')}"
        ).replace("于", "於")
        summary = f"正常（近24個月 {latest_event.label_zh} 1 次，{comp_str}）"
    else:
        summary = "正常（近24個月無合股/供股紀錄）"

    return CorpActionAnalysis(
        stock_code=stock_code,
        status=status,
        events=events,
        total_events_2y=total_events,
        consolidation_count=consol_cnt,
        rights_issue_count=rights_cnt,
        latest_event_date=latest_event_date,
        latest_completion_date=latest_completion_date,
        days_since_latest_completion=days_since_completion,
        summary=summary,
        source=source,
    )


class HKEXAnnouncementScraper:
    """Scraper for HKEXnews listed company announcements (past 24 months)."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": config.USER_AGENT,
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en-US;q=0.7,en;q=0.6",
                "Referer": "https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh",
                "X-Requested-With": "XMLHttpRequest",
            }
        )
        self._stock_id_map: Optional[Dict[str, str]] = None
        self._last_request_ts: float = 0.0
        self._prefer_playwright: bool = False

    def _polite_delay(self) -> None:
        """Sleep 1.0 - 2.0 seconds between HKEXnews announcement requests."""
        if self._last_request_ts > 0:
            elapsed = time.monotonic() - self._last_request_ts
            target = random.uniform(
                config.HKEX_ANN_DELAY_MIN_SEC,
                config.HKEX_ANN_DELAY_MAX_SEC,
            )
            remaining = target - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    def _load_stock_id_map(self) -> Dict[str, str]:
        """Download and cache HKEXnews SEHK stock code -> stockId map."""
        if self._stock_id_map is not None:
            return self._stock_id_map

        self._polite_delay()
        resp = self.session.get(
            config.HKEX_ACTIVE_STOCKS_URL,
            timeout=config.HKEX_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        items = resp.json()
        mapping: Dict[str, str] = {}
        for item in items:
            code = str(item.get("c", "")).strip()
            sid = item.get("i")
            if code and sid is not None:
                try:
                    mapping[normalize_hk_code(code)] = str(sid)
                except ValueError:
                    continue
        self._stock_id_map = mapping
        logger.debug("Loaded %d active SEHK stockIds from HKEXnews.", len(mapping))
        return mapping

    def _fetch_announcements_via_requests(
        self,
        stock_code: str,
        from_date: date,
        to_date: date,
    ) -> List[AnnouncementRecord]:
        """Query titleSearchServlet.do via requests and extract matching records."""
        id_map = self._load_stock_id_map()
        stock_id = id_map.get(stock_code)
        if not stock_id:
            logger.warning("Stock code %s not found in HKEXnews activestock_sehk_c.json", stock_code)
            return []

        params = {
            "sortDir": "0",
            "sortByOptions": "DateTime",
            "category": "0",
            "market": "SEHK",
            "stockId": stock_id,
            "documentType": "-1",
            "fromDate": from_date.strftime("%Y%m%d"),
            "toDate": to_date.strftime("%Y%m%d"),
            "title": "",
            "searchType": "0",
            "t1code": "-2",
            "t2Gcode": "-2",
            "t2code": "-2",
            "rowRange": "500",
            "lang": "ZH",
        }

        self._polite_delay()
        resp = self.session.get(
            config.HKEX_TITLE_SEARCH_URL,
            params=params,
            timeout=config.HKEX_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()

        raw_result = payload.get("result")
        items = json.loads(raw_result) if isinstance(raw_result, str) else (raw_result or [])

        # If recordCnt > 500, re-fetch with larger rowRange to ensure complete 24-month coverage
        record_cnt = int(payload.get("recordCnt") or 0)
        if record_cnt > len(items) and record_cnt <= 2500:
            params["rowRange"] = str(record_cnt)
            self._polite_delay()
            resp2 = self.session.get(
                config.HKEX_TITLE_SEARCH_URL,
                params=params,
                timeout=config.HKEX_REQUEST_TIMEOUT,
            )
            resp2.raise_for_status()
            payload2 = resp2.json()
            raw2 = payload2.get("result")
            items = json.loads(raw2) if isinstance(raw2, str) else (raw2 or [])

        records: List[AnnouncementRecord] = []
        for item in items:
            pub_date = _parse_hkex_date(str(item.get("DATE_TIME", "")))
            if pub_date is None or pub_date < from_date or pub_date > to_date:
                continue
            title = _clean_html_text(str(item.get("TITLE", "")))
            long_text = _clean_html_text(str(item.get("LONG_TEXT", "") or item.get("SHORT_TEXT", "")))
            doc_link = str(item.get("FILE_LINK", "")).strip()

            matches = _classify_announcement_title(title, long_text)
            for ev_type, is_comp in matches:
                records.append(
                    AnnouncementRecord(
                        pub_date=pub_date,
                        title=title or long_text,
                        event_type=ev_type,
                        is_completion=is_comp,
                        doc_link=doc_link,
                    )
                )
        return records

    def _fetch_announcements_via_playwright(
        self,
        stock_code: str,
        from_date: date,
        to_date: date,
    ) -> List[AnnouncementRecord]:
        """Playwright headless Chromium fallback for HKEXnews title search."""
        from playwright.sync_api import sync_playwright

        logger.info("Fetching HKEXnews announcements via Playwright fallback for %s...", stock_code)
        self._polite_delay()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    user_agent=config.USER_AGENT,
                    locale="zh-HK",
                )
                page = context.new_page()
                page.set_default_timeout(config.PLAYWRIGHT_TIMEOUT_MS)

                # Load active stock list & search servlet directly through Chromium's network stack
                page.goto("https://www1.hkexnews.hk/search/titlesearch.xhtml?lang=zh", wait_until="domcontentloaded")
                stock_data = page.evaluate(
                    """async (url) => {
                        const r = await fetch(url);
                        return await r.json();
                    }""",
                    config.HKEX_ACTIVE_STOCKS_URL,
                )
                stock_id = None
                for entry in stock_data:
                    if str(entry.get("c", "")).strip().zfill(5) == stock_code:
                        stock_id = str(entry.get("i"))
                        break

                if not stock_id:
                    return []

                query_url = (
                    f"{config.HKEX_TITLE_SEARCH_URL}?sortDir=0&sortByOptions=DateTime"
                    f"&category=0&market=SEHK&stockId={stock_id}&documentType=-1"
                    f"&fromDate={from_date.strftime('%Y%m%d')}&toDate={to_date.strftime('%Y%m%d')}"
                    f"&title=&searchType=0&t1code=-2&t2Gcode=-2&t2code=-2&rowRange=1000&lang=ZH"
                )
                payload = page.evaluate(
                    """async (url) => {
                        const r = await fetch(url);
                        return await r.json();
                    }""",
                    query_url,
                )
            finally:
                browser.close()

        raw_result = payload.get("result")
        items = json.loads(raw_result) if isinstance(raw_result, str) else (raw_result or [])

        records: List[AnnouncementRecord] = []
        for item in items:
            pub_date = _parse_hkex_date(str(item.get("DATE_TIME", "")))
            if pub_date is None or pub_date < from_date or pub_date > to_date:
                continue
            title = _clean_html_text(str(item.get("TITLE", "")))
            long_text = _clean_html_text(str(item.get("LONG_TEXT", "") or item.get("SHORT_TEXT", "")))
            doc_link = str(item.get("FILE_LINK", "")).strip()
            for ev_type, is_comp in _classify_announcement_title(title, long_text):
                records.append(
                    AnnouncementRecord(
                        pub_date=pub_date,
                        title=title or long_text,
                        event_type=ev_type,
                        is_completion=is_comp,
                        doc_link=doc_link,
                    )
                )
        return records

    def analyze_stock(
        self,
        stock_code: str,
        ccass: Optional[CCASSAnalysis] = None,
        reference_date: Optional[date] = None,
    ) -> CorpActionAnalysis:
        """Analyze past 24-month consolidation & rights issue history for `stock_code`."""
        code = normalize_hk_code(stock_code)
        if reference_date is None:
            reference_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).date()

        from_date = reference_date - timedelta(days=config.LOOKBACK_MONTHS * 30 + 10)
        to_date = reference_date

        records: List[AnnouncementRecord] = []
        source = "requests"

        if not self._prefer_playwright:
            try:
                records = self._fetch_announcements_via_requests(code, from_date, to_date)
                source = "requests"
            except Exception as exc:
                logger.warning(
                    "requests HKEXnews announcement fetch failed for %s: %s. Falling back to Playwright...",
                    code,
                    exc,
                )
                try:
                    records = self._fetch_announcements_via_playwright(code, from_date, to_date)
                    source = "playwright"
                    self._prefer_playwright = True
                except Exception as pw_exc:
                    logger.error("Playwright fallback for announcements failed (%s): %s", code, pw_exc)
                    raise
        else:
            records = self._fetch_announcements_via_playwright(code, from_date, to_date)
            source = "playwright"

        events = deduplicate_events(records, merge_days=config.EVENT_MERGE_DAYS)
        return evaluate_corp_action_status(
            stock_code=code,
            events=events,
            ccass=ccass,
            reference_date=reference_date,
            source=source,
        )
