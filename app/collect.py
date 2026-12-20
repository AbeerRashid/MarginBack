"""
MarginBack — Apify marketplace snapshot collector (app/collect.py)

Collects Uber Eats snapshots via Apify, caches by SHA-256 hash unless
force=True, and persists raw records under restaurants.raw_snapshot["uber_eats"].
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any

DEFAULT_ACTORS = {
    "uber_eats": os.getenv(
        "APIFY_UBER_EATS_ACTOR",
        "dataspryva/uber-eats-restaurant-menu-and-price-extractor",
    ),
}


def collect_snapshot(db, slug: str, source: str, url: str, force: bool = False) -> dict[str, Any]:
    if source not in DEFAULT_ACTORS:
        raise ValueError(f"Unsupported source '{source}'")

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

    prev_source = raw_snapshot.get(source) if isinstance(raw_snapshot.get(source), dict) else {}
    if (
        not force
        and prev_source.get("url") == url
        and isinstance(prev_source.get("items"), list)
        and len(prev_source["items"]) > 0
    ):
        return {
            "cached": True,
            "source": source,
            "run_id": prev_source.get("run_id"),
            "fetched_at": prev_source.get("fetched_at"),
            "item_count": len(prev_source["items"]),
        }

    token = os.getenv("APIFY_TOKEN") or os.getenv("APIFY_API_TOKEN")
    if not token:
        raise RuntimeError("APIFY_TOKEN is not configured")

    from apify_client import ApifyClient

    client = ApifyClient(token)
    actor_id = DEFAULT_ACTORS[source]
    run_input = {
        "restaurantUrls": [{"url": url}],
        "country": "ca",
        "location": "N3T 2L3",
    }

    run = client.actor(actor_id).call(run_input=run_input)
    run_id = run.get("id")
    dataset_id = run.get("defaultDatasetId")

    items: list[dict[str, Any]] = []
    if dataset_id:
        dataset_items = client.dataset(dataset_id).list_items().items or []
        items = [row for row in dataset_items if isinstance(row, dict)]

    payload_hash = hashlib.sha256(
        json.dumps(items, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    now = datetime.now(timezone.utc).isoformat()

    raw_snapshot[source] = {
        "url": url,
        "actor_id": actor_id,
        "run_id": run_id,
        "dataset_id": dataset_id,
        "content_hash": payload_hash,
        "fetched_at": now,
        "items": items,
    }

    db.table("restaurants").update(
        {
            "raw_snapshot": raw_snapshot,
            "apify_run_id": run_id,
            "snapshot_fetched_at": now,
            "updated_at": now,
        }
    ).eq("id", restaurant_id).execute()

    return {
        "cached": False,
        "source": source,
        "run_id": run_id,
        "fetched_at": now,
        "item_count": len(items),
    }
