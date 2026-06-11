"""One-time migration: restructure sharesansar_financials.json to period-keyed schema."""

from __future__ import annotations

import json
from pathlib import Path

from scrape_financials import OUTPUT_JSON, migrate_database


def main() -> None:
    if not OUTPUT_JSON.exists():
        raise SystemExit(f"Missing {OUTPUT_JSON}")

    with OUTPUT_JSON.open(encoding="utf-8") as f:
        data = json.load(f)

    migrated = migrate_database(data)

    with OUTPUT_JSON.open("w", encoding="utf-8") as f:
        json.dump(migrated, f, ensure_ascii=False, indent=2)

    period_counts: dict[str, int] = {}
    for company in migrated["companies"].values():
        for key in company.get("periods", {}):
            period_counts[key] = period_counts.get(key, 0) + 1

    print(f"Migrated {len(migrated['companies'])} companies")
    print("Periods in database:")
    for key in sorted(period_counts):
        print(f"  {key}: {period_counts[key]} companies")


if __name__ == "__main__":
    main()
