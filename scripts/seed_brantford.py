"""
MarginBack — Bulk Brantford Pilot Seeder (scripts/seed_brantford.py)

Reads a JSON list of pilot restaurants and calls:
  1. PUT  /admin/restaurants/{slug}/rates
  2. POST /admin/restaurants/{slug}/sync-direct (when direct_url is https and not TODO_REPLACE_)

Usage:
  BASE_URL="https://your-app.up.railway.app" \
  ADMIN_API_KEY="your-key" \
  python scripts/seed_brantford.py --file scripts/brantford_pilot.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import httpx

DEFAULT_PILOT = [
    {
        "slug": "sociable-kitchen-tavern",
        "direct_url": "https://sociabletavern.ca/",
        "rates": {
            "direct_pct": 0.029,
            "direct_flat_cad": 0.30,
            "uber_eats_pct": 0.30,
            "doordash_pct": 0.25,
            "skip_pct": 0.25,
            "avg_order_cad": 40.0,
            "monthly_uber_orders": 60,
            "monthly_dd_orders": 50,
            "monthly_skip_orders": 40,
            "rate_source": "estimated",
            "notes": "Pilot baseline",
        },
    },
    {
        "slug": "brandis-brantford",
        "direct_url": "https://brandis.ca/menu",
        "rates": {
            "direct_pct": 0.029,
            "direct_flat_cad": 0.30,
            "uber_eats_pct": 0.30,
            "doordash_pct": 0.25,
            "skip_pct": 0.25,
            "avg_order_cad": 40.0,
            "monthly_uber_orders": 60,
            "monthly_dd_orders": 50,
            "monthly_skip_orders": 40,
            "rate_source": "estimated",
            "notes": "Pilot baseline",
        },
    },
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed Brantford pilot rates and direct menus.")
    parser.add_argument("--file", type=Path, default=None, help="Optional JSON file of pilot rows.")
    parser.add_argument("--force", action="store_true", help="Pass force=true to /sync-direct.")
    parser.add_argument("--dry-run", action="store_true", help="Print actions without calling API.")
    args = parser.parse_args()

    base_url = os.getenv("BASE_URL", "").rstrip("/")
    admin_key = os.getenv("ADMIN_API_KEY", "")
    if not args.dry_run and (not base_url or not admin_key):
        print("ERROR: BASE_URL and ADMIN_API_KEY are required.", file=sys.stderr)
        return 1

    if args.file:
        rows = json.loads(args.file.read_text(encoding="utf-8"))
    else:
        rows = DEFAULT_PILOT

    headers = {"X-Admin-Key": admin_key, "Content-Type": "application/json"}

    with httpx.Client(timeout=30.0) as client:
        for entry in rows:
            slug = entry["slug"]
            rates = entry.get("rates") or {}
            direct_url = (entry.get("direct_url") or "").strip()

            if args.dry_run:
                print(f"[DRY-RUN] PUT /admin/restaurants/{slug}/rates")
                if direct_url.startswith("https://") and "TODO_REPLACE_" not in direct_url:
                    print(f"[DRY-RUN] POST /admin/restaurants/{slug}/sync-direct -> {direct_url}")
                else:
                    print(f"[DRY-RUN] SKIP sync-direct for {slug} (placeholder/missing https URL)")
                continue

            r_resp = client.put(
                f"{base_url}/admin/restaurants/{slug}/rates",
                headers=headers,
                json=rates,
            )
            print(f"[RATES] {slug}: HTTP {r_resp.status_code}")
            r_resp.raise_for_status()

            if direct_url.startswith("https://") and "TODO_REPLACE_" not in direct_url:
                s_resp = client.post(
                    f"{base_url}/admin/restaurants/{slug}/sync-direct",
                    headers=headers,
                    json={"url": direct_url, "force": args.force},
                )
                print(f"[SYNC]  {slug}: HTTP {s_resp.status_code} -> {s_resp.text[:200]}")
            else:
                print(f"[SYNC]  {slug}: skipped (replace TODO_REPLACE_* URL first)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
