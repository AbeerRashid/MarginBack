"""
MarginBack — direct & platform rate storage (app/rates.py)

Loads, validates, and upserts per-restaurant direct processing fees and
delivery-app commission rates in Supabase, recording an immutable history
entry on every update.
"""

from __future__ import annotations

from typing import Any

DEFAULT_DIRECT_PCT = 0.029
DEFAULT_DIRECT_FLAT_CAD = 0.30
DEFAULT_AVG_ORDER_CAD = 40.0

DEFAULT_PLATFORM_RATES = {
    "uber_eats": 0.30,
    "doordash": 0.25,
    "skip": 0.25,
}


def _get_restaurant_id(db, slug: str) -> str:
    resp = (
        db.table("restaurants")
        .select("id")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if not resp.data:
        raise LookupError(f"No restaurant with slug '{slug}'")
    return resp.data[0]["id"]


def get_restaurant_rates(db, slug: str) -> dict[str, Any]:
    restaurant_id = _get_restaurant_id(db, slug)
    resp = (
        db.table("restaurant_rates")
        .select(
            "restaurant_id, direct_pct, direct_flat_cad, "
            "uber_eats_pct, doordash_pct, skip_pct, "
            "avg_order_cad, monthly_uber_orders, monthly_dd_orders, monthly_skip_orders, "
            "rate_source, notes, updated_at"
        )
        .eq("restaurant_id", restaurant_id)
        .limit(1)
        .execute()
    )
    if resp.data:
        row = dict(resp.data[0])
        row["is_default"] = False
        return row

    return {
        "restaurant_id": restaurant_id,
        "direct_pct": DEFAULT_DIRECT_PCT,
        "direct_flat_cad": DEFAULT_DIRECT_FLAT_CAD,
        "uber_eats_pct": DEFAULT_PLATFORM_RATES["uber_eats"],
        "doordash_pct": DEFAULT_PLATFORM_RATES["doordash"],
        "skip_pct": DEFAULT_PLATFORM_RATES["skip"],
        "avg_order_cad": DEFAULT_AVG_ORDER_CAD,
        "monthly_uber_orders": 0,
        "monthly_dd_orders": 0,
        "monthly_skip_orders": 0,
        "rate_source": "estimated",
        "notes": None,
        "updated_at": None,
        "is_default": True,
    }


def upsert_restaurant_rates(db, slug: str, payload: dict[str, Any]) -> dict[str, Any]:
    restaurant_id = _get_restaurant_id(db, slug)

    record = {
        "restaurant_id": restaurant_id,
        "direct_pct": float(payload["direct_pct"]),
        "direct_flat_cad": float(payload["direct_flat_cad"]),
        "uber_eats_pct": payload.get("uber_eats_pct"),
        "doordash_pct": payload.get("doordash_pct"),
        "skip_pct": payload.get("skip_pct"),
        "avg_order_cad": float(payload.get("avg_order_cad", DEFAULT_AVG_ORDER_CAD)),
        "monthly_uber_orders": int(payload.get("monthly_uber_orders", 0)),
        "monthly_dd_orders": int(payload.get("monthly_dd_orders", 0)),
        "monthly_skip_orders": int(payload.get("monthly_skip_orders", 0)),
        "rate_source": payload.get("rate_source", "owner_submitted"),
        "notes": payload.get("notes"),
    }

    saved = (
        db.table("restaurant_rates")
        .upsert(record, on_conflict="restaurant_id")
        .execute()
    )

    # Append-only audit trail for every rate save
    db.table("restaurant_rate_history").insert(
        {
            "restaurant_id": restaurant_id,
            "direct_pct": record["direct_pct"],
            "direct_flat_cad": record["direct_flat_cad"],
            "uber_eats_pct": record["uber_eats_pct"],
            "doordash_pct": record["doordash_pct"],
            "skip_pct": record["skip_pct"],
            "rate_source": record["rate_source"],
        }
    ).execute()

    out = dict(saved.data[0]) if saved.data else record
    out["is_default"] = False
    return out
