"""
MarginBack — parse raw Uber Eats menu data (app/parse.py)

Input : the raw JSON we saved in restaurants.raw_snapshot["uber_eats"]["items"]
Output: rows in menu_items and platform_prices

What the raw data looks like (from your real Ring A Wing run):
    [ { "restaurantName": "...",
        "menu": [ { "sectionName": "Menu - Combos",
                    "items": [ {"itemId", "name", "description", "price", ...} ] } ] } ]

Two things the parser has to handle:
  1. The SAME item shows up in several sections (e.g. "Wings" appears in
     Featured, Save on Select Items and Wings). We keep one row per name.
  2. Promo sections ("Featured items", "Save on Select Items") are not real
     categories, so an item gets the first REAL section it appears in.

IMPORTANT: the price here is the price ON UBER EATS. It goes in
platform_prices. It is NOT the restaurant's own direct price, so menu_items.direct_price
stays empty until we collect the restaurant's own menu.
"""

from datetime import datetime, timezone

# Sections that are promotions, not real menu categories (compared in lowercase)
PROMO_SECTIONS = {"featured items", "save on select items"}


def clean_section(name):
    """'Menu - Combos' -> 'Combos'"""
    name = (name or "").strip()
    if name.lower().startswith("menu - "):
        name = name[len("menu - "):]
    return name or "Other"


def parse_uber_menu(raw_items):
    """Turn the raw Apify list into one clean dict per unique menu item."""
    seen = {}  # lowercase item name -> row, which is how we remove duplicates

    for restaurant in raw_items:
        for section in restaurant.get("menu", []):
            section_name = clean_section(section.get("sectionName"))
            is_promo = section_name.lower() in PROMO_SECTIONS

            for item in section.get("items", []):
                name = (item.get("name") or "").strip()
                price = item.get("price")
                if not name or price is None:  # skip rows we can't use
                    continue

                key = name.lower()
                if key not in seen:
                    # First time we see this item: create its row
                    seen[key] = {
                        "name": name,
                        "description": item.get("description"),
                        "category": None if is_promo else section_name,
                        "price": round(float(price), 2),
                        "is_available": bool(item.get("isAvailable", True)),
                    }
                elif seen[key]["category"] is None and not is_promo:
                    # Seen before only in a promo section; give it a real category now
                    seen[key]["category"] = section_name

    # Items that only ever appeared in promo sections
    for row in seen.values():
        if row["category"] is None:
            row["category"] = "Featured"

    return list(seen.values())


def save_uber_menu(db, slug):
    """Read the saved snapshot, parse it, and write menu_items + platform_prices."""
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
    snapshot = (restaurant["raw_snapshot"] or {}).get("uber_eats")
    if not snapshot:
        raise ValueError("No uber_eats snapshot yet. Run the collect step first.")

    parsed = parse_uber_menu(snapshot["items"])
    if not parsed:
        raise ValueError("The snapshot has no menu items to parse.")

    # 1. Upsert = insert new rows, update existing ones (matched on restaurant_id + name)
    item_rows = [
        {
            "restaurant_id": restaurant["id"],
            "name": p["name"],
            "description": p["description"],
            "category": p["category"],
            "is_available": p["is_available"],
        }
        for p in parsed
    ]
    saved = db.table("menu_items").upsert(item_rows, on_conflict="restaurant_id,name").execute()
    id_by_name = {row["name"]: row["id"] for row in saved.data}  # name -> new row id

    # 2. One Uber Eats price per item (matched on menu_item_id + platform)
    now = datetime.now(timezone.utc).isoformat()
    price_rows = [
        {
            "menu_item_id": id_by_name[p["name"]],
            "platform": "uber_eats",
            "price": p["price"],
            "fetched_at": now,
        }
        for p in parsed
    ]
    db.table("platform_prices").upsert(price_rows, on_conflict="menu_item_id,platform").execute()

    return {"menu_items": len(item_rows), "uber_eats_prices": len(price_rows)}