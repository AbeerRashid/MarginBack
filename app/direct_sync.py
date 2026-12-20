"""
MarginBack — Supabase snapshot cache & direct price upsert (app/direct_sync.py)

Saves raw direct-menu results under restaurants.raw_snapshot["direct_web"],
skips DB writes when direct_menu_hash matches (unless force=True), and
upserts menu_items.direct_price + platform_prices ('direct') without Apify.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

from app.direct_menu import fetch_direct_menu

_PRICE_NUM_RE = re.compile(r"(\d+(?:\.\d{1,2})?)")


def _parse_price(raw_price: Any) -> float | None:
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
        return round(val, 2) if val > 0 else None
    match = _PRICE_NUM_RE.search(str(raw_price).replace(",", ""))
    if not match:
        return None
    val = float(match.group(1))
    return round(val, 2) if val > 0 else None


def sync_direct_menu(db, slug: str, url: str, force: bool = False) -> dict[str, Any]:
    found = (
        db.table("restaurants")
        .select("id, raw_snapshot, direct_menu_hash")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if not found.data:
        raise LookupError(f"No restaurant with slug '{slug}'")

    restaurant = found.data[0]
    restaurant_id = restaurant["id"]
    snapshot = dict(restaurant.get("raw_snapshot") or {})

    payload = fetch_direct_menu(url)
    content_hash = payload["content_hash"]
    now = datetime.now(timezone.utc).isoformat()

    if not force and restaurant.get("direct_menu_hash") == content_hash:
        return {
            "cached": True,
            "method": payload["method"],
            "items_seen": len(payload["items"]),
            "updated_items": 0,
        }

    snapshot["direct_web"] = {
        "fetched_at": now,
        "source_url": payload["source_url"],
        "method": payload["method"],
        "content_hash": content_hash,
        "items": payload["items"],
    }
    (
        db.table("restaurants")
        .update(
            {
                "raw_snapshot": snapshot,
                "direct_menu_hash": content_hash,
                "direct_menu_fetched_at": now,
            }
        )
        .eq("id", restaurant_id)
        .execute()
    )

    cleaned: dict[str, tuple[str, float]] = {}
    for row in payload["items"]:
        name = (row.get("name") or "").strip()
        price = _parse_price(row.get("price"))
        if not name or price is None:
            continue
        key = name.lower()
        if key not in cleaned:
            cleaned[key] = (name, price)

    if not cleaned:
        return {
            "cached": False,
            "method": payload["method"],
            "items_seen": len(payload["items"]),
            "updated_items": 0,
        }

    existing_resp = (
        db.table("menu_items")
        .select("id, name, category, description, is_available")
        .eq("restaurant_id", restaurant_id)
        .execute()
    )
    existing_by_key = {
        row["name"].strip().lower(): row for row in (existing_resp.data or [])
    }

    item_rows = []
    for key, (name, price) in cleaned.items():
        existing = existing_by_key.get(key)
        item_rows.append(
            {
                "restaurant_id": restaurant_id,
                "name": existing["name"] if existing else name,
                "category": existing["category"] if existing else "Direct Menu",
                "description": existing["description"] if existing else None,
                "is_available": existing["is_available"] if existing else True,
                "direct_price": price,
                "direct_price_source": f"direct_{payload['method']}",
                "direct_price_updated_at": now,
            }
        )

    saved = (
        db.table("menu_items")
        .upsert(item_rows, on_conflict="restaurant_id,name")
        .execute()
    )

    id_by_key = {
        row["name"].strip().lower(): row["id"] for row in (saved.data or [])
    }
    price_rows = []
    for key, (_, price) in cleaned.items():
        menu_item_id = id_by_key.get(key)
        if menu_item_id:
            price_rows.append(
                {
                    "menu_item_id": menu_item_id,
                    "platform": "direct",
                    "price": price,
                    "fetched_at": now,
                }
            )

    if price_rows:
        db.table("platform_prices").upsert(
            price_rows, on_conflict="menu_item_id,platform"
        ).execute()

    return {
        "cached": False,
        "method": payload["method"],
        "items_seen": len(payload["items"]),
        "updated_items": len(item_rows),
    }
