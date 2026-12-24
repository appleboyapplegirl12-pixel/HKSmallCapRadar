"""Layer 2: HKEXnews CCASS Shareholding Scraper with requests + Playwright fallback."""

from __future__ import annotations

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
from market_screener import normalize_hk_code

logger = logging.getLogger(__name__)


@dataclass
class BrokerHolding:
    """Single CCASS participant holding entry."""

    participant_id: str
    participant_name: str
    shares: int
    pct: float


@dataclass
class CCASSSnapshot:
    """Parsed CCASS shareholding table for a single stock on a single date."""

    stock_code: str
    stock_name: str
    query_date: date
    holdings: List[BrokerHolding] = field(default_factory=list)
    ccass_total_shares: int = 0
    ccass_total_pct: float = 0.0
    top5_pct: float = 0.0
    top10_pct: float = 0.0


@dataclass
class CCASSAnalysis:
    """Comparison between latest trading day and 5 trading days prior."""

    stock_code: str
    stock_name: str
    latest_date: date
    prev_date: date
    top5_pct: float
    top10_pct: float
    top5_delta_5d: float
    ccass_total_pct: float
    ccass_total_delta_5d: float
    top_buyer_broker: str
    top_buyer_delta_pct: float
    top_buyer_delta_shares: int
    source: str = "requests"


def _clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _parse_int(text: str) -> int:
    cleaned = re.sub(r"[^\d-]", "", text or "")
    if not cleaned or cleaned == "-":
        return 0
    return int(cleaned)


def _parse_pct(text: str) -> float:
    match = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%?", text or "")
    if not match:
        return 0.0
    return float(match.group(1))


def _strip_mobile_label(cell_text: str) -> str:
    """HKEXnews responsive cells include labels like '參與者編號: B01234'."""
    text = _clean_text(cell_text)
    if ":" in text:
        parts = text.split(":", 1)
        # Only strip prefix if it looks like a HKEX mobile label
        label = parts[0].strip()
        if any(
            kw in label
            for kw in (
                "參與者",
                "持股量",
                "百分比",
                "地址",
                "Participant",
                "Shareholding",
                "Address",
                "Name",
            )
        ):
            return parts[1].strip()
    return text


def _is_no_record_page(soup: BeautifulSoup) -> bool:
    """Detect whether HKEXnews returned a 'no matching record' response."""
    no_data = soup.select_one(".ccass-search-no-data, .search-no-data, #pnlResultNoData")
    if no_data and _clean_text(no_data.get_text()):
        return True
    page_text = soup.get_text(" ", strip=True)
    if "沒有找到紀錄" in page_text or "No match record" in page_text:
        return True
    return False


def _parse_ccass_html(html: str, stock_code: str, query_date: date) -> Optional[CCASSSnapshot]:
    """Parse HKEXnews CCASS HTML page into a CCASSSnapshot.

    Returns None if there is no valid record for the given date.
    Raises ValueError if the page does not look like a valid HKEXnews CCASS page
    (e.g., anti-bot challenge or broken HTML), triggering Playwright fallback.
    """
    soup = BeautifulSoup(html, "lxml")

    # Sanity check: ensure this is actually the HKEXnews CCASS page
    if soup.find("input", {"name": "txtStockCode"}) is None and "searchsdw" not in html.lower():
        raise ValueError("Response does not look like HKEXnews CCASS page (possible anti-bot block)")

    if _is_no_record_page(soup):
        return None

    # Extract stock name from input or header
    stock_name = ""
    name_input = soup.find("input", {"name": "txtStockName"})
    if name_input and name_input.get("value"):
        stock_name = _clean_text(name_input["value"])

    # Parse holdings table
    table = soup.select_one("table.table-scroll, table.table-sort, #pnlResultNormal table")
    if table is None:
        # Check all tables to find one with participant columns
        for tbl in soup.find_all("table"):
            headers_text = _clean_text(tbl.get_text(" "))
            if "參與者編號" in headers_text or "Participant ID" in headers_text:
                table = tbl
                break

    if table is None:
        return None

    holdings: List[BrokerHolding] = []
    tbody = table.find("tbody") or table
    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 4:
            continue

        # Standard HKEXnews columns:
        # 0: Participant ID, 1: Name, 2: Address, 3: Shareholding, 4: % of Issued Shares
        def _cell_val(td) -> str:
            body_div = td.select_one(".mobile-list-body")
            if body_div is not None:
                return _clean_text(body_div.get_text(" "))
            return _strip_mobile_label(td.get_text(" "))

        part_id = _cell_val(tds[0])
        part_name = _cell_val(tds[1])

        if len(tds) >= 5:
            shares = _parse_int(_cell_val(tds[3]))
            pct = _parse_pct(_cell_val(tds[4]))
        else:
            shares = _parse_int(_cell_val(tds[2]))
            pct = _parse_pct(_cell_val(tds[3]))

        if shares <= 0 and pct <= 0:
            continue

        holdings.append(
            BrokerHolding(
                participant_id=part_id,
                participant_name=part_name,
                shares=shares,
                pct=pct,
            )
        )

    if not holdings:
        return None

    # Sort descending by shares to be certain Top 5 / Top 10 are accurate
    holdings.sort(key=lambda h: (h.shares, h.pct), reverse=True)
    top5_pct = round(sum(h.pct for h in holdings[:5]), 2)
    top10_pct = round(sum(h.pct for h in holdings[:10]), 2)

    # Parse CCASS summary total shareholding & percentage
    ccass_total_shares = 0
    ccass_total_pct = 0.0

    summary_panel = soup.select_one("#pnlResultSummary, .ccass-search-summary")
    if summary_panel is not None:
        # Look for the total row (總數 / Total)
        rows = summary_panel.select(".ccass-search-datarow, tr")
        for row in rows:
            row_text = _clean_text(row.get_text(" "))
            if "總數" in row_text or "Total" in row_text:
                # Extract numeric values in summary row
                val_divs = row.select(".value, .summary-value, td")
                nums = [_clean_text(v.get_text(" ")) for v in val_divs if _clean_text(v.get_text(" "))]
                for item in nums:
                    if "%" in item:
                        ccass_total_pct = _parse_pct(item)
                    elif re.fullmatch(r"[\d,]+", item):
                        val = _parse_int(item)
                        if val > ccass_total_shares:
                            ccass_total_shares = val

        # Fallback regex over summary panel text if structure differs
        if ccass_total_pct <= 0:
            summary_text = _clean_text(summary_panel.get_text(" "))
            m = re.search(r"(?:總數|Total)[^\d%]*([\d,]+)\s+([\d.]+)\s*%", summary_text)
            if m:
                ccass_total_shares = _parse_int(m.group(1))
                ccass_total_pct = float(m.group(2))

    # Final fallback: sum of parsed holdings
    if ccass_total_pct <= 0:
        ccass_total_shares = sum(h.shares for h in holdings)
        ccass_total_pct = round(sum(h.pct for h in holdings), 2)

    return CCASSSnapshot(
        stock_code=stock_code,
        stock_name=stock_name or stock_code,
        query_date=query_date,
        holdings=holdings,
        ccass_total_shares=ccass_total_shares,
        ccass_total_pct=round(ccass_total_pct, 2),
        top5_pct=top5_pct,
        top10_pct=top10_pct,
    )


class CCASSScraper:
    """Scraper for HKEXnews CCASS shareholding data with requests + Playwright fallback."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": config.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en-US;q=0.7,en;q=0.6",
                "Referer": config.CCASS_URL,
                "Origin": "https://www3.hkexnews.hk",
                "Connection": "keep-alive",
            }
        )
        self._last_request_ts: float = 0.0
        self._hidden_fields: Optional[Dict[str, str]] = None
        self._prefer_playwright: bool = False

    def _polite_delay(self) -> None:
        """Sleep a random 1.5 - 3.0 seconds between HKEXnews requests."""
        if self._last_request_ts > 0:
            elapsed = time.monotonic() - self._last_request_ts
            target = random.uniform(config.CCASS_DELAY_MIN_SEC, config.CCASS_DELAY_MAX_SEC)
            remaining = target - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    def _extract_hidden_fields(self, html: str) -> Dict[str, str]:
        """Extract ASP.NET hidden form fields (__VIEWSTATE, etc.) from HTML."""
        soup = BeautifulSoup(html, "lxml")
        fields: Dict[str, str] = {}
        for inp in soup.find_all("input", {"type": "hidden"}):
            name = inp.get("name")
            if name:
                fields[name] = inp.get("value", "")
        if "__VIEWSTATE" not in fields:
            raise ValueError("Missing __VIEWSTATE hidden field in HKEXnews response")
        return fields

    def _init_session_fields(self) -> Dict[str, str]:
        """Perform initial GET request to obtain fresh ASP.NET hidden form tokens."""
        self._polite_delay()
        resp = self.session.get(config.CCASS_URL, timeout=config.CCASS_REQUEST_TIMEOUT)
        resp.raise_for_status()
        fields = self._extract_hidden_fields(resp.text)
        self._hidden_fields = fields
        return fields

    def _fetch_via_requests(self, stock_code: str, query_date: date) -> Optional[CCASSSnapshot]:
        """Fetch CCASS snapshot for (stock_code, query_date) using requests.Session."""
        if not self._hidden_fields:
            self._init_session_fields()

        assert self._hidden_fields is not None
        today_hk = datetime.now(ZoneInfo(config.HK_TIMEZONE)).strftime("%Y%m%d")
        date_str = query_date.strftime("%Y/%m/%d")

        payload = dict(self._hidden_fields)
        payload.update(
            {
                "__EVENTTARGET": "btnSearch",
                "__EVENTARGUMENT": "",
                "today": today_hk,
                "sortBy": "shareholding",
                "sortDirection": "desc",
                "alertMsg": "",
                "txtShareholdingDate": date_str,
                "txtStockCode": stock_code,
                "txtStockName": "",
                "txtParticipantID": "",
                "txtParticipantName": "",
                "txtSelPartID": "",
            }
        )

        self._polite_delay()
        resp = self.session.post(
            config.CCASS_URL,
            data=payload,
            timeout=config.CCASS_REQUEST_TIMEOUT,
        )
        resp.raise_for_status()

        # Refresh hidden fields for subsequent POST requests
        try:
            self._hidden_fields = self._extract_hidden_fields(resp.text)
        except ValueError:
            self._hidden_fields = None

        return _parse_ccass_html(resp.text, stock_code, query_date)

    def _fetch_via_playwright(self, stock_code: str, query_date: date) -> Optional[CCASSSnapshot]:
        """Fallback fetcher using headless Chromium via Playwright."""
        from playwright.sync_api import sync_playwright

        date_str = query_date.strftime("%Y/%m/%d")
        logger.info("Fetching CCASS via Playwright fallback: %s on %s", stock_code, date_str)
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
                page.goto(config.CCASS_URL, wait_until="domcontentloaded")

                # Fill stock code & shareholding date (date input may be readonly on HKEXnews)
                page.fill("#txtStockCode", stock_code)
                page.evaluate(
                    """(dateStr) => {
                        const el = document.querySelector('#txtShareholdingDate');
                        if (el) {
                            el.removeAttribute('readonly');
                            el.value = dateStr;
                            el.dispatchEvent(new Event('change', { bubbles: true }));
                        }
                    }""",
                    date_str,
                )

                with page.expect_navigation(wait_until="domcontentloaded"):
                    page.click("#btnSearch")

                page.wait_for_load_state("networkidle", timeout=15_000)
                html = page.content()
            finally:
                browser.close()

        return _parse_ccass_html(html, stock_code, query_date)

    def fetch_snapshot(self, stock_code: str, query_date: date) -> Tuple[Optional[CCASSSnapshot], str]:
        """Fetch CCASS snapshot for a single date, with automatic Playwright fallback."""
        code = normalize_hk_code(stock_code)

        if not self._prefer_playwright:
            try:
                snap = self._fetch_via_requests(code, query_date)
                return snap, "requests"
            except Exception as exc:
                logger.warning(
                    "requests CCASS fetch failed for %s (%s): %s. Falling back to Playwright...",
                    code,
                    query_date.isoformat(),
                    exc,
                )
                self._hidden_fields = None

        try:
            snap = self._fetch_via_playwright(code, query_date)
            self._prefer_playwright = True
            return snap, "playwright"
        except Exception as exc:
            logger.error(
                "Playwright fallback also failed for %s (%s): %s",
                code,
                query_date.isoformat(),
                exc,
            )
            raise

    @staticmethod
    def _previous_weekday(d: date) -> date:
        """Return `d` if weekday, else move back to Friday."""
        while d.weekday() >= 5:  # 5=Sat, 6=Sun
            d -= timedelta(days=1)
        return d

    @staticmethod
    def _subtract_weekdays(d: date, n_days: int) -> date:
        """Move back `n_days` weekdays (Mon-Fri)."""
        cur = d
        remaining = n_days
        while remaining > 0:
            cur -= timedelta(days=1)
            if cur.weekday() < 5:
                remaining -= 1
        return cur

    def _find_nearest_valid_snapshot(
        self,
        stock_code: str,
        start_date: date,
        max_backtrack_days: int = config.CCASS_MAX_BACKTRACK_DAYS,
    ) -> Tuple[Optional[CCASSSnapshot], str]:
        """Find the latest valid CCASS record on or before `start_date`, backtracking up to N days."""
        source = "requests"
        checked_dates = set()
        for offset in range(max_backtrack_days + 1):
            candidate = start_date - timedelta(days=offset)
            if candidate.weekday() >= 5 or candidate in checked_dates:
                continue
            checked_dates.add(candidate)
            logger.debug("Querying CCASS for %s on %s", stock_code, candidate.strftime("%Y/%m/%d"))
            snap, source = self.fetch_snapshot(stock_code, candidate)
            if snap is not None:
                return snap, source
        return None, source

    def analyze_stock(self, stock_code: str, reference_date: Optional[date] = None) -> Optional[CCASSAnalysis]:
        """Fetch latest CCASS snapshot and 5-trading-days-ago snapshot and compute metrics."""
        code = normalize_hk_code(stock_code)
        if reference_date is None:
            reference_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).date()

        start_latest = self._previous_weekday(reference_date)
        latest_snap, source = self._find_nearest_valid_snapshot(code, start_latest)
        if latest_snap is None:
            logger.warning("No recent CCASS data found for %s within %d days.", code, config.CCASS_MAX_BACKTRACK_DAYS)
            return None

        target_prev_date = self._subtract_weekdays(
            latest_snap.query_date,
            config.CCASS_LOOKBACK_TRADING_DAYS,
        )
        prev_snap, source_prev = self._find_nearest_valid_snapshot(code, target_prev_date)
        if prev_snap is None:
            logger.warning(
                "No historical CCASS data found for %s around %s (5 trading days before %s).",
                code,
                target_prev_date.isoformat(),
                latest_snap.query_date.isoformat(),
            )
            return None

        top5_delta = round(latest_snap.top5_pct - prev_snap.top5_pct, 2)
        ccass_total_delta = round(latest_snap.ccass_total_pct - prev_snap.ccass_total_pct, 2)

        # Find broker with largest positive share increase over the 5-day window
        prev_map: Dict[str, BrokerHolding] = {}
        for h in prev_snap.holdings:
            key = h.participant_id or h.participant_name
            prev_map[key] = h

        best_broker_name = "無明顯增持"
        best_delta_shares = 0
        best_delta_pct = 0.0

        for h in latest_snap.holdings:
            key = h.participant_id or h.participant_name
            prev_h = prev_map.get(key)
            prev_shares = prev_h.shares if prev_h else 0
            prev_pct = prev_h.pct if prev_h else 0.0
            delta_shares = h.shares - prev_shares
            delta_pct = round(h.pct - prev_pct, 2)
            if delta_shares > best_delta_shares:
                best_delta_shares = delta_shares
                best_delta_pct = delta_pct
                best_broker_name = (
                    f"{h.participant_name} ({h.participant_id})"
                    if h.participant_id
                    else h.participant_name
                )

        return CCASSAnalysis(
            stock_code=code,
            stock_name=latest_snap.stock_name,
            latest_date=latest_snap.query_date,
            prev_date=prev_snap.query_date,
            top5_pct=latest_snap.top5_pct,
            top10_pct=latest_snap.top10_pct,
            top5_delta_5d=top5_delta,
            ccass_total_pct=latest_snap.ccass_total_pct,
            ccass_total_delta_5d=ccass_total_delta,
            top_buyer_broker=best_broker_name,
            top_buyer_delta_pct=best_delta_pct,
            top_buyer_delta_shares=best_delta_shares,
            source=source_prev if source_prev == "playwright" else source,
        )
