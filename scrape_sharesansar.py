"""Scrape all companies from ShareSansar company-list API across all sectors."""

import csv
import json
import re
import time
import urllib.parse
import urllib.request
from html import unescape

BASE_URL = "https://www.sharesansar.com/company-list"
PAGE_SIZE = 50  # API returns empty results when length > 50

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36"
)

API_HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": USER_AGENT,
    "Referer": "https://www.sharesansar.com/company-list",
}

PAGE_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "User-Agent": USER_AGENT,
}


def fetch_url(url: str, *, api: bool = False) -> str:
    headers = API_HEADERS if api else PAGE_HEADERS
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")


def strip_html(value: str) -> str:
    if not value:
        return ""
    text = unescape(re.sub(r"<[^>]+>", "", value))
    return text.strip()


def get_sectors() -> dict[int, str]:
    html = fetch_url(BASE_URL, api=False)
    sectors: dict[int, str] = {}

    select_match = re.search(
        r'<select[^>]*id="sector"[^>]*>(.*?)</select>', html, re.S | re.I
    )
    search_html = select_match.group(1) if select_match else html

    for match in re.finditer(
        r'<option\s+value="(\d+)"[^>]*>([^<]+)</option>', search_html, re.I
    ):
        sector_id = int(match.group(1))
        sector_name = unescape(match.group(2)).strip()
        if sector_id > 0:
            sectors[sector_id] = sector_name

    if not sectors:
        raise RuntimeError("Could not find sector options on company-list page")
    return sectors


def build_api_url(sector_id: int, start: int, length: int) -> str:
    params = {
        "draw": "1",
        "start": str(start),
        "length": str(length),
        "search[value]": "",
        "search[regex]": "false",
        "sector": str(sector_id),
    }
    return f"{BASE_URL}?{urllib.parse.urlencode(params)}"


def fetch_sector_page(sector_id: int, start: int, length: int) -> dict:
    url = build_api_url(sector_id, start, length)
    raw = fetch_url(url, api=True)
    return json.loads(raw)


def scrape_sector(sector_id: int, sector_name: str) -> list[dict]:
    rows: list[dict] = []
    start = 0

    while True:
        payload = fetch_sector_page(sector_id, start, PAGE_SIZE)
        data = payload.get("data") or []
        total = int(payload.get("recordsFiltered") or payload.get("recordsTotal") or 0)

        for item in data:
            rows.append(
                {
                    "sector_id": sector_id,
                    "sector_name": sector_name,
                    "symbol": strip_html(item.get("symbol", "")),
                    "companyname": strip_html(item.get("companyname", "")),
                    "shares": item.get("shares", ""),
                    "prom_share": item.get("prom_share", ""),
                    "public_share": item.get("public_share", ""),
                    "prom_share_per": strip_html(item.get("prom_share_per", "")),
                    "public_share_per": strip_html(item.get("public_share_per", "")),
                    "paidup": item.get("paidup", ""),
                    "paidupcap": item.get("paidupcap", ""),
                    "marketcap": item.get("marketcap", ""),
                    "listing_date": item.get("listing_date", ""),
                    "ltp": item.get("ltp", ""),
                    "date": item.get("date", ""),
                }
            )

        start += len(data)
        if start >= total or not data:
            break
        time.sleep(0.3)

    return rows


def main() -> None:
    sectors = get_sectors()
    print(f"Found {len(sectors)} sectors")

    all_rows: list[dict] = []
    for sector_id in sorted(sectors):
        sector_name = sectors[sector_id]
        sector_rows = scrape_sector(sector_id, sector_name)
        print(f"  sector {sector_id:2d} ({sector_name}): {len(sector_rows)} companies")
        all_rows.extend(sector_rows)
        time.sleep(0.3)

    fieldnames = [
        "sector_id",
        "sector_name",
        "symbol",
        "companyname",
        "shares",
        "prom_share",
        "public_share",
        "prom_share_per",
        "public_share_per",
        "paidup",
        "paidupcap",
        "marketcap",
        "listing_date",
        "ltp",
        "date",
    ]

    csv_path = "sharesansar_companies.csv"
    json_path = "sharesansar_companies.json"

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(all_rows, f, indent=2, ensure_ascii=False)

    print(f"\nTotal companies scraped: {len(all_rows)}")
    print(f"Saved: {csv_path}")
    print(f"Saved: {json_path}")


if __name__ == "__main__":
    main()
