"""Layer 3B: HKEX Disclosure of Interests (SDI) Substantial Shareholder & Director Monitor."""

from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import config
from market_screener import normalize_hk_code

logger = logging.getLogger(__name__)

# SDI status constants
SDI_INSIDER_BUYING = "INSIDER_BUYING"
SDI_INSIDER_SELLING = "INSIDER_SELLING"
SDI_NONE = "NONE"

# HKEX Part XV DION event codes
# On-market acquisition / purchase codes (場內增持)
ON_MARKET_BUY_CODES = {"1001", "1101", "103"}
# Reduction / disposal / sale codes (減持)
SELL_CODE_PREFIXES = ("120", "160")
SELL_EXACT_CODES = {"104", "106", "107", "1201", "1202", "1601", "1602"}


@dataclass
class SDIRecord:
    """Single SDI notice filed by a Substantial Shareholder or Director."""

    form_serial: str
    filer_name: str
    role: str                     # "大股東" or "董事"
    event_date: date
    event_code: str
    direction: str                # "BUY" (場內增持), "SELL" (減持), or "OTHER"
    shares: int
    avg_price: Optional[float]
    currency: str
    post_shares: int
    post_pct: Optional[float]


@dataclass
class SDIAnalysis:
    """30-day SDI net insider activity summary for a single HK stock."""

    stock_code: str
    status: str                                    # INSIDER_BUYING / INSIDER_SELLING / NONE
    summary: str = "近30日無異動"
    records: List[SDIRecord] = field(default_factory=list)
    buy_count: int = 0
    sell_count: int = 0
    total_buy_shares: int = 0
    total_sell_shares: int = 0
    latest_post_pct: Optional[float] = None
    weighted_avg_price: Optional[float] = None
    source: str = "requests"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "")).strip()


def _parse_ddmmyyyy(text: str) -> Optional[date]:
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", text or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _parse_long_number(cell_text: str) -> int:
    """Extract the Long position '(L)' integer from cells like '58,494(L) | 0(S)'."""
    if not cell_text:
        return 0
    m = re.search(r"([\d,]+)\s*\(L\)", cell_text, flags=re.IGNORECASE)
    if m:
        return int(m.group(1).replace(",", ""))
    m_plain = re.search(r"([\d,]+)", cell_text)
    if m_plain:
        return int(m_plain.group(1).replace(",", ""))
    return 0


def _parse_long_pct(cell_text: str) -> Optional[float]:
    """Extract the Long position '(L)' percentage from cells like '62.40(L) | 0.00(S)'."""
    if not cell_text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*%?\s*\(L\)", cell_text, flags=re.IGNORECASE)
    if m:
        return float(m.group(1))
    m_plain = re.search(r"(\d+(?:\.\d+)?)", cell_text)
    if m_plain:
        return float(m_plain.group(1))
    return None


def _parse_avg_price(cell_text: str) -> Tuple[Optional[float], str]:
    """Parse average price cell such as 'HKD 425.2400' -> (425.24, 'HKD')."""
    text = _clean(cell_text)
    if not text:
        return None, "HKD"
    m = re.search(r"([A-Z]{3})?\s*(\d+(?:,\d{3})*(?:\.\d+)?)", text)
    if not m:
        return None, "HKD"
    currency = m.group(1) or "HKD"
    price = float(m.group(2).replace(",", ""))
    return (price if price > 0 else None), currency


def _infer_role(form_serial: str, default_role: str = "大股東") -> str:
    """Identify whether a filing is from a Director or Substantial Shareholder."""
    prefix = (form_serial or "").strip().upper()[:2]
    if prefix in ("DA", "DB", "DC"):
        return "董事"
    if prefix in ("CS", "IS"):
        return "大股東"
    return default_role


def _classify_direction(
    reason_cell: str,
    avg_price: Optional[float],
) -> Tuple[str, str]:
    """Extract HKEX DI event code and classify direction into BUY / SELL / OTHER.

    Only Long position (L) transactions are considered for insider buying/selling.
    """
    text = _clean(reason_cell)
    # Check if this notice is strictly a Short position (S) without Long position (L)
    has_l = "(L)" in text.upper()
    has_s = "(S)" in text.upper()
    if has_s and not has_l:
        codes = re.findall(r"\b\d{3,5}\b", text)
        return (codes[0] if codes else ""), "OTHER"

    codes = re.findall(r"\b\d{3,5}\b", text)
    primary_code = codes[0] if codes else ""

    for code in codes:
        if code in ON_MARKET_BUY_CODES:
            return code, "BUY"
        if code in SELL_EXACT_CODES or code.startswith(SELL_CODE_PREFIXES):
            return code, "SELL"

    # Secondary check: general increase code (100x / 110x) with cash average price -> on-market buy
    if avg_price is not None and avg_price > 0:
        for code in codes:
            if code.startswith(("100", "110")):
                return code, "BUY"

    return primary_code, "OTHER"


def _parse_notice_list_html(html: str, from_date: date, to_date: date) -> List[SDIRecord]:
    """Parse HKEX SDI NSAllFormList.aspx HTML table into SDIRecord list."""
    soup = BeautifulSoup(html, "lxml")

    page_text = soup.get_text(" ", strip=True)
    if "沒有找到任何紀錄" in page_text or "No record found" in page_text:
        return []

    target_table = None
    for tbl in soup.find_all("table"):
        if tbl.find("table") is not None:
            continue
        txt = tbl.get_text(" ", strip=True)
        if ("表格序號" in txt and "作出披露的原因" in txt) or (
            "Form Serial Number" in txt and "Reason for Disclosure" in txt
        ):
            target_table = tbl
            break

    if target_table is None:
        return []

    records: List[SDIRecord] = []
    seen_keys = set()

    rows = target_table.find_all("tr")
    for tr in rows[1:]:
        cells = [_clean(c.get_text(" | ", strip=True)) for c in tr.find_all("td")]
        if len(cells) < 8:
            continue

        form_serial = cells[0].replace("|", "").strip()
        if not form_serial or form_serial == "表格序號":
            continue

        filer_name = cells[1].replace(" | ", " ").strip()
        reason_cell = cells[2]
        shares = _parse_long_number(cells[3])
        avg_price, currency = _parse_avg_price(cells[4])
        post_shares = _parse_long_number(cells[5])
        post_pct = _parse_long_pct(cells[6])
        event_date = _parse_ddmmyyyy(cells[7])

        if event_date is None or event_date < from_date or event_date > to_date:
            continue

        event_code, direction = _classify_direction(reason_cell, avg_price)
        role = _infer_role(form_serial)

        dedup_key = (filer_name, event_date, event_code, shares, direction)
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        records.append(
            SDIRecord(
                form_serial=form_serial,
                filer_name=filer_name,
                role=role,
                event_date=event_date,
                event_code=event_code,
                direction=direction,
                shares=shares,
                avg_price=avg_price,
                currency=currency,
                post_shares=post_shares,
                post_pct=post_pct,
            )
        )

    records.sort(key=lambda r: r.event_date, reverse=True)
    return records


def summarize_sdi_records(
    stock_code: str,
    records: List[SDIRecord],
    source: str = "requests",
) -> SDIAnalysis:
    """Aggregate 30-day SDI notices into INSIDER_BUYING / INSIDER_SELLING / NONE."""
    buys = [r for r in records if r.direction == "BUY" and r.shares > 0]
    sells = [r for r in records if r.direction == "SELL" and r.shares > 0]

    total_buy_shares = sum(r.shares for r in buys)
    total_sell_shares = sum(r.shares for r in sells)

    def _calc_weighted_price(items: List[SDIRecord]) -> Optional[float]:
        num = sum(r.shares * r.avg_price for r in items if r.avg_price and r.shares > 0)
        den = sum(r.shares for r in items if r.avg_price and r.shares > 0)
        return round(num / den, 3) if den > 0 else None

    def _roles_label(items: List[SDIRecord]) -> str:
        roles = sorted({r.role for r in items})
        if len(roles) == 2:
            return "董事/大股東"
        return roles[0] if roles else "董事/大股東"

    # Classify status:
    # - INSIDER_SELLING if any sell exists and (no buys OR sell volume is material >= 25% of buy volume)
    # - INSIDER_BUYING if on-market buy exists without material selling
    # - NONE otherwise
    if sells and (not buys or total_sell_shares >= total_buy_shares * 0.25):
        status = SDI_INSIDER_SELLING
        focus = sells
        action_zh = "減持"
    elif buys:
        status = SDI_INSIDER_BUYING
        focus = buys
        action_zh = "增持"
    else:
        return SDIAnalysis(
            stock_code=stock_code,
            status=SDI_NONE,
            summary="近30日無異動",
            records=records,
            buy_count=0,
            sell_count=0,
            total_buy_shares=0,
            total_sell_shares=0,
            source=source,
        )

    w_avg_price = _calc_weighted_price(focus)
    latest_rec = focus[0]
    latest_pct = latest_rec.post_pct
    role_str = _roles_label(focus)

    details: List[str] = []
    if latest_pct is not None:
        details.append(f"最新持股 {latest_pct:.2f}%")
    if w_avg_price is not None:
        details.append(f"均價 ${w_avg_price:.3f}")
    detail_str = f"（{'，'.join(details)}）" if details else ""

    summary = f"{role_str}近30日{action_zh} {len(focus)} 次{detail_str}"

    return SDIAnalysis(
        stock_code=stock_code,
        status=status,
        summary=summary,
        records=records,
        buy_count=len(buys),
        sell_count=len(sells),
        total_buy_shares=total_buy_shares,
        total_sell_shares=total_sell_shares,
        latest_post_pct=latest_pct,
        weighted_avg_price=w_avg_price,
        source=source,
    )


class HKEXSDIScraper:
    """Scraper for HKEX Disclosure of Interests (SDI) 30-day notices."""

    def __init__(self) -> None:
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": config.USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-HK,zh-TW;q=0.9,zh;q=0.8,en-US;q=0.7,en;q=0.6",
                "Connection": "keep-alive",
            }
        )
        self._last_request_ts: float = 0.0
        self._prefer_playwright: bool = False

    def _polite_delay(self) -> None:
        """Sleep 1.5 - 2.5 seconds between HKEX SDI requests."""
        if self._last_request_ts > 0:
            elapsed = time.monotonic() - self._last_request_ts
            target = random.uniform(
                config.SDI_DELAY_MIN_SEC,
                config.SDI_DELAY_MAX_SEC,
            )
            remaining = target - elapsed
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_ts = time.monotonic()

    @staticmethod
    def _find_all_notices_link(html: str, base_url: str) -> Optional[str]:
        """Locate the '所有披露權益通知' (NSAllFormList.aspx) link on NSSrchCorpList."""
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "NSAllFormList.aspx" in href:
                return urljoin(base_url, href)
        return None

    def _fetch_sdi_via_requests(
        self,
        stock_code: str,
        from_date: date,
        to_date: date,
    ) -> List[SDIRecord]:
        """Query SDI corporate search and parse NSAllFormList via requests."""
        sd = from_date.strftime("%d/%m/%Y")
        ed = to_date.strftime("%d/%m/%Y")

        # Direct GET to NSSrchCorpList avoids extra ViewState round-trip while staying official
        corp_list_url = (
            f"{config.HKEX_SDI_CORP_LIST_URL}"
            f"?sa1=cl&scsd={sd}&sced={ed}&sc={stock_code}&src=MAIN&lang=ZH&g_lang=zh-HK"
        )
        self._polite_delay()
        resp = self.session.get(corp_list_url, timeout=config.HKEX_REQUEST_TIMEOUT)
        resp.raise_for_status()

        if "NSSrchCorp" not in resp.text and "披露權益" not in resp.text:
            raise ValueError("Unexpected response from HKEX SDI corp list (possible block)")

        all_forms_url = self._find_all_notices_link(resp.text, resp.url)
        if not all_forms_url:
            # No matching listed corporation or no SDI filings in window
            return []

        self._polite_delay()
        resp2 = self.session.get(all_forms_url, timeout=config.HKEX_REQUEST_TIMEOUT)
        resp2.raise_for_status()

        if "披露權益" not in resp2.text and "Disclosure of Interests" not in resp2.text:
            raise ValueError("Unexpected response from HKEX SDI notices list")

        return _parse_notice_list_html(resp2.text, from_date, to_date)

    def _fetch_sdi_via_playwright(
        self,
        stock_code: str,
        from_date: date,
        to_date: date,
    ) -> List[SDIRecord]:
        """Headless Chromium Playwright fallback for HKEX SDI search."""
        from playwright.sync_api import sync_playwright

        sd = from_date.strftime("%d/%m/%Y")
        ed = to_date.strftime("%d/%m/%Y")
        logger.info("Fetching HKEX SDI via Playwright fallback for %s (%s - %s)...", stock_code, sd, ed)
        self._polite_delay()

        corp_list_url = (
            f"{config.HKEX_SDI_CORP_LIST_URL}"
            f"?sa1=cl&scsd={sd}&sced={ed}&sc={stock_code}&src=MAIN&lang=ZH&g_lang=zh-HK"
        )

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    user_agent=config.USER_AGENT,
                    locale="zh-HK",
                )
                page = context.new_page()
                page.set_default_timeout(config.PLAYWRIGHT_TIMEOUT_MS)
                page.goto(corp_list_url, wait_until="domcontentloaded")
                corp_html = page.content()
                all_forms_url = self._find_all_notices_link(corp_html, page.url)
                if not all_forms_url:
                    return []

                self._polite_delay()
                page.goto(all_forms_url, wait_until="domcontentloaded")
                notices_html = page.content()
            finally:
                browser.close()

        return _parse_notice_list_html(notices_html, from_date, to_date)

    def analyze_stock(
        self,
        stock_code: str,
        reference_date: Optional[date] = None,
    ) -> SDIAnalysis:
        """Fetch past 30 days SDI filings and return summarized insider activity."""
        code = normalize_hk_code(stock_code)
        if reference_date is None:
            reference_date = datetime.now(ZoneInfo(config.HK_TIMEZONE)).date()

        from_date = reference_date - timedelta(days=config.SDI_LOOKBACK_DAYS)
        to_date = reference_date

        records: List[SDIRecord] = []
        source = "requests"

        if not self._prefer_playwright:
            try:
                records = self._fetch_sdi_via_requests(code, from_date, to_date)
                source = "requests"
            except Exception as exc:
                logger.warning(
                    "requests HKEX SDI fetch failed for %s: %s. Falling back to Playwright...",
                    code,
                    exc,
                )
                try:
                    records = self._fetch_sdi_via_playwright(code, from_date, to_date)
                    source = "playwright"
                    self._prefer_playwright = True
                except Exception as pw_exc:
                    logger.error("Playwright fallback for SDI failed (%s): %s", code, pw_exc)
                    raise
        else:
            records = self._fetch_sdi_via_playwright(code, from_date, to_date)
            source = "playwright"

        return summarize_sdi_records(code, records, source=source)
