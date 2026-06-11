"""Scrape quarterly financials for equity tickers from ShareSansar.

Data is stored as a ticker database keyed by fiscal period (e.g. 2082_Q3).
Re-run each quarter to append or refresh the latest period; sector comes from CSV.
"""

from __future__ import annotations

import csv
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from pathlib import Path

BASE_URL = "https://www.sharesansar.com"
COMPANIES_CSV = Path(__file__).with_name("sharesansar_companies.csv")
OUTPUT_JSON = Path(__file__).with_name("sharesansar_financials.json")
CHECKPOINT_JSON = Path(__file__).with_name("sharesansar_financials_checkpoint.json")

EXCLUDED_SECTORS = {
    "Mutual Fund",
    "Corporate Debentures",
    "Promoter Share",
    "Government Bonds",
    "Preference Share",
}

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

REQUEST_DELAY_SEC = 0.4
CHECKPOINT_EVERY = 10

PERIOD_HEADER_RE = re.compile(
    r"^(?P<ordinal>\d+)(?:st|nd|rd|th)\s+Quarter\s+(?P<fy_start>\d{4})/(?P<fy_end>\d{4})$",
    re.I,
)
ORDINAL_LABELS = {1: "1st Quarter", 2: "2nd Quarter", 3: "3rd Quarter", 4: "4th Quarter"}


def slugify_symbol(symbol: str) -> str:
    return symbol.strip().lower()


def normalize_tab_key(href: str, label: str) -> str:
    href_key = href.lstrip("#").lower()
    mapping = {
        "balance": "balance_sheet",
        "profitloss": "profit_and_loss",
        "keymetrics": "key_metrics",
        "ratioanalysis": "ratio_analysis",
        "keyratios": "key_ratios",
        "others": "others",
    }
    if href_key in mapping:
        return mapping[href_key]
    slug = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
    return slug or href_key


def parse_period_header(header: str) -> dict | None:
    """Parse '3rd Quarter 2082/2083' into structured period fields."""
    match = PERIOD_HEADER_RE.match(header.strip())
    if not match:
        return None

    quarter = int(match.group("ordinal"))
    fy_start = int(match.group("fy_start"))
    fy_end = int(match.group("fy_end"))
    fiscal_year = f"{fy_start}/{fy_end}"
    period_key = f"{fy_start}_Q{quarter}"

    return {
        "period_key": period_key,
        "fiscal_year": fiscal_year,
        "fiscal_year_start": fy_start,
        "fiscal_year_end": fy_end,
        "quarter": quarter,
        "quarter_label": ORDINAL_LABELS.get(quarter, f"Q{quarter}"),
        "period_label": f"{ORDINAL_LABELS.get(quarter, f'Q{quarter}')} {fiscal_year}",
    }


def period_sort_key(period_key: str) -> tuple[int, int]:
    match = re.match(r"^(\d{4})_Q(\d)$", period_key)
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


class _TableParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._in_row = False
        self._in_cell = False
        self._current_table: list[list[str]] | None = None
        self._current_row: list[str] | None = None
        self._cell_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._in_table = True
            self._current_table = []
        elif self._in_table and tag == "tr":
            self._in_row = True
            self._current_row = []
        elif self._in_row and tag in {"td", "th"}:
            self._in_cell = True
            self._cell_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._in_cell:
            text = unescape("".join(self._cell_parts)).strip()
            text = re.sub(r"\s+", " ", text)
            if self._current_row is not None:
                self._current_row.append(text)
            self._in_cell = False
            self._cell_parts = []
        elif tag == "tr" and self._in_row:
            if self._current_table is not None and self._current_row is not None:
                if any(cell for cell in self._current_row):
                    self._current_table.append(self._current_row)
            self._in_row = False
            self._current_row = None
        elif tag == "table" and self._in_table:
            if self._current_table:
                self.tables.append(self._current_table)
            self._in_table = False
            self._current_table = None

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_parts.append(data)


def parse_tables(html: str) -> list[list[list[str]]]:
    parser = _TableParser()
    parser.feed(html)
    return parser.tables


def table_to_records(table: list[list[str]]) -> dict:
    if not table:
        return {"columns": [], "rows": []}

    header = table[0]
    columns = header if len(header) > 1 else ["particular", "value"]
    rows: list[dict[str, str]] = []

    for raw_row in table[1:]:
        if not raw_row:
            continue
        if len(raw_row) == 1:
            rows.append({columns[0]: raw_row[0]})
            continue
        row: dict[str, str] = {}
        for idx, value in enumerate(raw_row):
            key = columns[idx] if idx < len(columns) else f"column_{idx + 1}"
            row[key] = value
        rows.append(row)

    return {"columns": columns, "rows": rows}


def normalize_table(table: dict) -> dict:
    columns = table.get("columns", [])
    rows = table.get("rows", [])
    particulars_label = columns[0] if columns else "Particulars"
    value_columns = columns[1:] if len(columns) > 1 else []

    normalized_rows: list[dict[str, str]] = []
    for row in rows:
        particular = row.get(particulars_label, "")
        value = ""
        for col in value_columns:
            if col in row:
                value = row[col]
                break
        normalized_rows.append({"particular": particular, "value": value})

    return {
        "particulars_label": particulars_label,
        "rows": normalized_rows,
    }


def extract_period_from_raw_tabs(tabs: dict[str, dict]) -> dict | None:
    """Find period metadata from table column headers (ShareSansar's only source)."""
    for tab in tabs.values():
        for table in tab.get("tables", []):
            for col in table.get("columns", [])[1:]:
                period = parse_period_header(col)
                if period:
                    return period
    return None


def normalize_financial_tabs(tabs: dict[str, dict]) -> dict[str, dict]:
    normalized: dict[str, dict] = {}
    for key, tab in tabs.items():
        normalized[key] = {
            "tab_label": tab.get("tab_label", ""),
            "tab_id": tab.get("tab_id", ""),
            "tables": [normalize_table(t) for t in tab.get("tables", [])],
        }
    return normalized


def period_has_data(tabs: dict[str, dict]) -> bool:
    for tab in tabs.values():
        for table in tab.get("tables", []):
            for row in table.get("rows", []):
                particular = row.get("particular", "").strip().lower()
                value = row.get("value", "").strip()
                if particular and particular != "no data available" and value:
                    return True
    return False


def parse_financial_html(html: str) -> dict[str, dict]:
    tabs: list[tuple[str, str, str]] = []
    for match in re.finditer(
        r'<li[^>]*>\s*<a[^>]*data-toggle="tab"[^>]*href="([^"]+)"[^>]*>(.*?)</a>\s*</li>',
        html,
        re.S | re.I,
    ):
        href = match.group(1).strip()
        label = re.sub(r"<[^>]+>", "", match.group(2))
        label = unescape(re.sub(r"\s+", " ", label)).strip()
        tabs.append((href, label, normalize_tab_key(href, label)))

    financials: dict[str, dict] = {}
    for href, label, key in tabs:
        pane_match = re.search(
            rf'<div[^>]*id="{re.escape(href.lstrip("#"))}"[^>]*>(.*?)</div>\s*(?=<div[^>]*id=|</div>\s*</div>\s*$)',
            html,
            re.S | re.I,
        )
        pane_html = pane_match.group(1) if pane_match else ""
        tables = [table_to_records(t) for t in parse_tables(pane_html)]
        financials[key] = {
            "tab_label": label,
            "tab_id": href.lstrip("#"),
            "tables": tables,
        }

    return financials


def build_company_record(row: dict[str, str], meta: dict[str, str]) -> dict:
    return {
        "symbol": meta["symbol"],
        "companyname": row.get("companyname", ""),
        "sector_name": row.get("sector_name", ""),
        "sector_id": row.get("sector_id", ""),
        "company_id": meta["company_id"],
        "periods": {},
    }


def merge_period(company: dict, period: dict, financial_tabs: dict[str, dict]) -> None:
    period_key = period["period_key"]
    company.setdefault("periods", {})[period_key] = {
        "period_key": period_key,
        "fiscal_year": period["fiscal_year"],
        "fiscal_year_start": period["fiscal_year_start"],
        "fiscal_year_end": period["fiscal_year_end"],
        "quarter": period["quarter"],
        "quarter_label": period["quarter_label"],
        "period_label": period["period_label"],
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "financial_tabs": financial_tabs,
    }
    latest = max(company["periods"], key=period_sort_key)
    company["latest_period"] = latest


class ShareSansarClient:
    def __init__(self) -> None:
        jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    def _request(self, url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> str:
        base_headers = {"User-Agent": USER_AGENT}
        if headers:
            base_headers.update(headers)
        req = urllib.request.Request(
            url,
            data=data,
            headers=base_headers,
            method="POST" if data is not None else "GET",
        )
        with self.opener.open(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def fetch_company_meta(self, symbol: str) -> dict[str, str]:
        slug = slugify_symbol(symbol)
        page_url = f"{BASE_URL}/company/{slug}"
        html = self._request(page_url)

        def extract(div_id: str) -> str:
            match = re.search(rf'id="{div_id}"[^>]*>([^<]+)<', html)
            if not match:
                raise ValueError(f"Missing #{div_id} on page for {symbol}")
            return unescape(match.group(1)).strip()

        token_match = re.search(r'<meta name="_token" content="([^"]+)"', html)
        if not token_match:
            raise ValueError(f"Missing CSRF token for {symbol}")

        return {
            "company_id": extract("companyid"),
            "symbol": extract("symbol"),
            "csrf_token": token_match.group(1),
            "page_url": page_url,
        }

    def fetch_quarterly_financials(self, meta: dict[str, str], *, sector_name: str) -> str:
        payload = urllib.parse.urlencode(
            {
                "company": meta["company_id"],
                "symbol": meta["symbol"],
                "sector": sector_name,
            }
        ).encode()
        return self._request(
            f"{BASE_URL}/company-quarterly-report",
            data=payload,
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "*/*",
                "X-CSRF-TOKEN": meta["csrf_token"],
                "Referer": meta["page_url"],
            },
        )


def load_companies() -> list[dict[str, str]]:
    with COMPANIES_CSV.open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    return [r for r in rows if r["sector_name"] not in EXCLUDED_SECTORS]


def load_database() -> dict:
    if OUTPUT_JSON.exists():
        with OUTPUT_JSON.open(encoding="utf-8") as f:
            return json.load(f)
    if CHECKPOINT_JSON.exists():
        with CHECKPOINT_JSON.open(encoding="utf-8") as f:
            checkpoint = json.load(f)
        return {"metadata": {}, "companies": checkpoint}
    return {"metadata": {}, "companies": {}}


def save_checkpoint(companies: dict[str, dict]) -> None:
    with CHECKPOINT_JSON.open("w", encoding="utf-8") as f:
        json.dump(companies, f, ensure_ascii=False)


def scrape_ticker(client: ShareSansarClient, row: dict[str, str], existing: dict | None) -> dict:
    symbol = row["symbol"]
    meta = client.fetch_company_meta(symbol)
    html = client.fetch_quarterly_financials(meta, sector_name=row["sector_name"])
    raw_tabs = parse_financial_html(html)

    company = existing or build_company_record(row, meta)
    company["symbol"] = meta["symbol"]
    company["companyname"] = row.get("companyname", company.get("companyname", ""))
    company["sector_name"] = row.get("sector_name", company.get("sector_name", ""))
    company["sector_id"] = row.get("sector_id", company.get("sector_id", ""))
    company["company_id"] = meta["company_id"]

    period = extract_period_from_raw_tabs(raw_tabs)
    if period and period_has_data(normalize_financial_tabs(raw_tabs)):
        merge_period(company, period, normalize_financial_tabs(raw_tabs))
    elif not company.get("periods"):
        company["latest_period"] = None

    return company


def migrate_legacy_company(legacy: dict) -> dict:
    """Convert old financial_tabs-at-root layout to periods dict."""
    if "periods" in legacy and legacy["periods"]:
        return legacy

    company = {
        "symbol": legacy.get("symbol", ""),
        "companyname": legacy.get("companyname", ""),
        "sector_name": legacy.get("sector_name_csv") or legacy.get("sector_name", ""),
        "sector_id": legacy.get("sector_id", ""),
        "company_id": legacy.get("company_id", ""),
        "periods": {},
    }

    raw_tabs = legacy.get("financial_tabs", {})
    if not raw_tabs:
        company["latest_period"] = None
        return company

    period = extract_period_from_raw_tabs(raw_tabs)
    if not period:
        company["latest_period"] = None
        return company

    normalized = normalize_financial_tabs(raw_tabs)
    if period_has_data(normalized):
        scraped_at = legacy.get("scraped_at", datetime.now(timezone.utc).isoformat())
        period_key = period["period_key"]
        company["periods"][period_key] = {
            "period_key": period_key,
            "fiscal_year": period["fiscal_year"],
            "fiscal_year_start": period["fiscal_year_start"],
            "fiscal_year_end": period["fiscal_year_end"],
            "quarter": period["quarter"],
            "quarter_label": period["quarter_label"],
            "period_label": period["period_label"],
            "scraped_at": scraped_at,
            "financial_tabs": normalized,
        }
        company["latest_period"] = period_key
    else:
        company["latest_period"] = None

    return company


def migrate_database(data: dict) -> dict:
    companies = {}
    for symbol, company in data.get("companies", {}).items():
        companies[symbol] = migrate_legacy_company(company)

    metadata = data.get("metadata", {})
    metadata["schema_version"] = 2
    metadata["period_key_format"] = "{fiscal_year_start}_Q{quarter}"
    metadata["fiscal_year_format"] = "BS YYYY/YYYY"
    metadata["migrated_at"] = datetime.now(timezone.utc).isoformat()

    return {"metadata": metadata, "companies": companies}


def main() -> None:
    companies = load_companies()
    database = load_database()
    results: dict[str, dict] = database.get("companies", {})
    results = {symbol: migrate_legacy_company(c) for symbol, c in results.items()}
    client = ShareSansarClient()
    errors: list[dict[str, str]] = []

    print(f"Equity tickers to scrape: {len(companies)}")
    print(f"Already in database: {len(results)}")

    for idx, row in enumerate(companies, start=1):
        symbol = row["symbol"]
        existing = results.get(symbol)

        try:
            company = scrape_ticker(client, row, existing)
            period = company.get("latest_period")
            period_count = len(company.get("periods", {}))
            results[symbol] = company
            print(f"[{idx}/{len(companies)}] {symbol}: latest={period} periods={period_count}")
        except Exception as exc:  # noqa: BLE001 - collect per-ticker failures
            msg = str(exc)
            errors.append({"symbol": symbol, "error": msg})
            print(f"[{idx}/{len(companies)}] {symbol}: ERROR - {msg}")

        if idx % CHECKPOINT_EVERY == 0:
            save_checkpoint(results)

        time.sleep(REQUEST_DELAY_SEC)

    payload = {
        "metadata": {
            "source": BASE_URL,
            "schema_version": 2,
            "period_key_format": "{fiscal_year_start}_Q{quarter}",
            "fiscal_year_format": "BS YYYY/YYYY",
            "scraped_at": datetime.now(timezone.utc).isoformat(),
            "excluded_sectors": sorted(EXCLUDED_SECTORS),
            "total_companies": len(results),
            "errors": errors,
        },
        "companies": results,
    }

    with OUTPUT_JSON.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    save_checkpoint(results)
    print(f"\nSaved {len(results)} companies to {OUTPUT_JSON}")
    if errors:
        print(f"Errors: {len(errors)}")


if __name__ == "__main__":
    main()
