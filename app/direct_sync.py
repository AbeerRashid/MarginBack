"""
MarginBack — direct website menu sync (app/direct_sync.py)

Fetches a restaurant's direct menu using app/direct_menu.py, caches the
snapshot & SHA-256 content_hash in restaurants.raw_snapshot["direct_web"],
and upserts menu_items.direct_price without overwriting platform_prices.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.direct_menu import fetch_direct_menu


def sync_direct_menu(db, slug: str, url: str, force: bool = False) -> dict[str, Any]:
    found = (
        db.table("restaurants")
        .select("id, raw_snapshot")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if not found.data:
        raise LookupError(f"No restaurant with slug '{slug}'")

    restaurant = found.data[0]
    restaurant_id = restaurant["id"]
    raw_snapshot = restaurant.get("raw_snapshot")
    if not isinstance(raw_snapshot, dict):
        raw_snapshot = {}

    prev_direct = raw_snapshot.get("direct_web") if isinstance(raw_snapshot.get("direct_web"), dict) else {}
    prev_hash = prev_direct.get("content_hash")

    extracted = fetch_direct_menu(url)
    content_hash = extracted["content_hash"]
    now = datetime.now(timezone.utc).isoformat()

    cached = (not force) and (prev_hash == content_hash) and (prev_direct.get("url") == url)

    if not cached:
        raw_snapshot["direct_web"] = {
            "url": url,
            "final_url": extracted["final_url"],
            "method": extracted["method"],
            "content_hash": content_hash,
            "fetched_at": now,
            "item_count": len(extracted["items"]),
        }
        db.table("restaurants").update(
            {
                "raw_snapshot": raw_snapshot,
                "snapshot_fetched_at": now,
                "updated_at": now,
            }
        ).eq("id", restaurant_id).execute()

    items = extracted["items"]
    upserted_count = 0
    if items:
        rows = [
            {
                "restaurant_id": restaurant_id,
                "name": item["name"],
                "description": item.get("description"),
                "category": item.get("category") or "Direct Menu",
                "direct_price": item["price"],
                "is_available": True,
            }
            for item in items
        ]
        saved = (
            db.table("menu_items")
            .upsert(rows, on_conflict="restaurant_id,name")
            .execute()
        )
        upserted_count = len(saved.data or rows)

    return {
        "slug": slug,
        "cached": cached,
        "method": extracted["method"],
        "content_hash": content_hash,
        "fetched_at": now,
        "item_count": len(items),
        "upserted_items": upserted_count,
    }
