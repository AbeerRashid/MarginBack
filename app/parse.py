"""
MarginBack — parse raw Uber Eats menu data (app/parse.py)

Input : the raw JSON saved in restaurants.raw_snapshot["uber_eats"]["items"]
Output: rows in menu_items and platform_prices

Defensive guarantees:
  * Handles empty, non-list, or malformed Apify snapshots without crashing.
  * Tolerates alternate section/item/price keys across actor versions.
  * Normalizes names case-insensitively during deduplication and upserts so
    casing differences never trigger KeyError on menu_item_id lookup.
  * Leaves menu_items.direct_price untouched (populated by app/direct_sync.py).
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any

PROMO_SECTIONS = {"featured items", "save on select items", "featured"}
_PRICE_NUM_RE = re.compile(r"(\d+(?:\.\d{1,2})?)")


def clean_section(name: Any) -> str:
    """'Menu - Combos' -> 'Combos'"""
    text = str(name or "").strip()
    if text.lower().startswith("menu - "):
        text = text[len("menu - ") :].strip()
    return text or "Other"


def _parse_price(raw_price: Any) -> float | None:
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        val = float(raw_price)
        return round(val, 2) if val >= 0 else None
    if isinstance(raw_price, dict):
        for k in ("price", "amount", "value", "formatted"):
            if k in raw_price:
                parsed = _parse_price(raw_price[k])
                if parsed is not None:
                    return parsed
        return None

    cleaned = str(raw_price).replace(",", "").strip()
    match = _PRICE_NUM_RE.search(cleaned)
    if not match:
        return None
    try:
        val = float(match.group(1))
    except ValueError:
        return None
    return round(val, 2) if val >= 0 else None


def _extract_sections(record: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("menu", "sections", "categories", "menuSections"):
        value = record.get(key)
        if isinstance(value, list):
            return [s for s in value if isinstance(s, dict)]
    return []


def _extract_items(section: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("items", "menuItems", "products", "dishes"):
        value = section.get(key)
        if isinstance(value, list):
            return [i for i in value if isinstance(i, dict)]
    return []


def parse_uber_menu(raw_items: Any) -> list[dict[str, Any]]:
    """Turn raw Apify dataset records into one clean dict per unique menu item."""
    if not isinstance(raw_items, list):
        return []

    seen: dict[str, dict[str, Any]] = {}

    for record in raw_items:
        if not isinstance(record, dict):
            continue

        sections = _extract_sections(record)
        # Fallback if an actor emits flat items directly on the record
        if not sections and ("name" in record or "title" in record):
            sections = [{"sectionName": "Other", "items": [record]}]

        for section in sections:
            raw_section = (
                section.get("sectionName")
                or section.get("name")
                or section.get("title")
                or section.get("category")
            )
            section_name = clean_section(raw_section)
            is_promo = section_name.lower() in PROMO_SECTIONS

            for item in _extract_items(section):
                raw_name = item.get("name") or item.get("title") or item.get("itemName")
                name = str(raw_name or "").strip()
                raw_price = (
                    item.get("price")
                    if "price" in item
                    else item.get("priceAmount") or item.get("amount")
                )
                price = _parse_price(raw_price)
                if not name or price is None:
                    continue

                key = name.lower()
                description = item.get("description")
                if description is not None:
                    description = str(description).strip() or None
                is_available = bool(item.get("isAvailable", item.get("available", True)))

                if key not in seen:
                    seen[key] = {
                        "name": name,
                        "description": description,
                        "category": None if is_promo else section_name,
                        "price": price,
                        "is_available": is_available,
                    }
                else:
                    existing = seen[key]
                    if existing["category"] is None and not is_promo:
                        existing["category"] = section_name
                    if existing["description"] is None and description:
                        existing["description"] = description

    for row in seen.values():
        if row["category"] is None:
            row["category"] = "Featured"

    return list(seen.values())


def save_uber_menu(db, slug: str) -> dict[str, int]:
    """Read the saved snapshot, parse it defensively, and upsert menu_items + platform_prices."""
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
    raw_snapshot = restaurant.get("raw_snapshot")
    if not isinstance(raw_snapshot, dict):
        raise ValueError("No raw_snapshot found yet. Run the collect step first.")

    snapshot = raw_snapshot.get("uber_eats")
    if not isinstance(snapshot, dict):
        raise ValueError("No uber_eats snapshot yet. Run the collect step first.")

    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise ValueError("The snapshot has no menu items to parse.")

    parsed = parse_uber_menu(raw_items)
    if not parsed:
        raise ValueError(
            "Snapshot contained records, but zero valid menu items/prices matched the parser."
        )

    restaurant_id = restaurant["id"]
    item_rows = [
        {
            "restaurant_id": restaurant_id,
            "name": p["name"],
            "description": p["description"],
            "category": p["category"],
            "is_available": p["is_available"],
        }
        for p in parsed
    ]

    saved = (
        db.table("menu_items")
        .upsert(item_rows, on_conflict="restaurant_id,name")
        .execute()
    )

    id_by_key = {
        str(row["name"]).strip().lower(): row["id"]
        for row in (saved.data or [])
        if row.get("name") and row.get("id")
    }

    # If upsert returns partial rows, fetch matching restaurant items as a fallback
    if len(id_by_key) < len(parsed):
        existing_resp = (
            db.table("menu_items")
            .select("id, name")
            .eq("restaurant_id", restaurant_id)
            .execute()
        )
        for row in existing_resp.data or []:
            if row.get("name") and row.get("id"):
                id_by_key.setdefault(str(row["name"]).strip().lower(), row["id"])

    now = datetime.now(timezone.utc).isoformat()
    price_rows = []
    skipped_unmapped = 0
    for p in parsed:
        menu_item_id = id_by_key.get(p["name"].strip().lower())
        if not menu_item_id:
            skipped_unmapped += 1
            continue
        price_rows.append(
            {
                "menu_item_id": menu_item_id,
                "platform": "uber_eats",
                "price": p["price"],
                "fetched_at": now,
            }
        )

    if price_rows:
        db.table("platform_prices").upsert(
            price_rows, on_conflict="menu_item_id,platform"
        ).execute()

    return {
        "menu_items": len(item_rows),
        "uber_eats_prices": len(price_rows),
        "skipped_unmapped": skipped_unmapped,
    }
