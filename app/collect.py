"""
MarginBack — data collection (app/collect.py)

Job: given a restaurant and a delivery-app page URL, fetch the raw data with
Apify ONCE, save it in Postgres, and re-use it afterwards.

Why we store the RAW result first (and parse it later):
  * Apify charges per run/result. A saved copy means re-parsing is free.
  * Actors change their output format. With the raw copy saved, a parser
    fix never costs another scrape.

Where it is saved: restaurants.raw_snapshot (a jsonb column), shaped like:
    {
      "uber_eats": {
        "fetched_at": "2026-12-20T15:04:05+00:00",
        "actor": "dataspryva/uber-eats-restaurant-menu-and-price-extractor",
        "items": [ ...exactly what Apify returned... ]
      }
    }
Each source (uber_eats, doordash, skip) is cached separately inside that one column.
"""

import os
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------
# Which Apify actor to use for each source.
# Actors are community-built and can change or disappear, so the IDs are
# overridable from .env (APIFY_ACTOR_UBER_EATS=...) without touching code.
# DoorDash and Skip are intentionally missing: we add them one at a time,
# after Uber Eats works end to end.
# ---------------------------------------------------------------------
DEFAULT_ACTORS = {
    "uber_eats": "dataspryva/uber-eats-restaurant-menu-and-price-extractor",
}


def actor_for(source: str) -> str:
    """Return the actor ID for a source, preferring the .env override."""
    env_name = f"APIFY_ACTOR_{source.upper()}"
    actor = os.getenv(env_name) or DEFAULT_ACTORS.get(source)
    if not actor:
        raise ValueError(f"No Apify actor configured for source '{source}'")
    return actor


def build_run_input(source: str, url: str) -> dict:
    """
    The JSON we send to the actor. Every actor has its own input shape.
    CHECK THIS against the actor's 'Input' tab on apify.com before your
    first run, because a wrong field name means a wasted paid run.
    """
    if source == "uber_eats":
        return {
            "mode": "menus",                 # "scrape menus from the URLs I give you"
            "country": "ca",                 # Canada
            "location": "N3T 2L3",           # Brantford postcode; Uber Eats results depend on it
            "restaurantUrls": [url],         # the restaurant's Uber Eats page
            "maxMenuItemsPerRestaurant": 300,  # cost cap per run (duplicates count toward it)
        }
    raise ValueError(f"Unsupported source '{source}'")


def collect_snapshot(db, slug: str, source: str, url: str,
                     force: bool = False, max_age_days: int = 30) -> dict:
    """
    Fetch (or re-use) the raw data for one restaurant + source.

    db            Supabase client (service_role)
    slug          the restaurant's slug, e.g. "willow-table"
    force         True = ignore the cache and pay for a fresh scrape
    max_age_days  how old a cached copy may be before we refresh it

    Returns {"cached": bool, "fetched_at": str, "item_count": int}.
    """
    # 1. Find the restaurant and read whatever we already saved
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
    snapshot = restaurant["raw_snapshot"] or {}

    # 2. Cache check: is there a copy for this source that is fresh enough?
    cached = snapshot.get(source)
    if cached and not force:
        age = datetime.now(timezone.utc) - datetime.fromisoformat(cached["fetched_at"])
        if age < timedelta(days=max_age_days):
            return {
                "cached": True,
                "fetched_at": cached["fetched_at"],
                "item_count": len(cached["items"]),
            }

    # 3. No usable cache -> run Apify (this is the step that costs money)
    from apify_client import ApifyClient  # imported here so the app starts without it

    token = os.getenv("APIFY_TOKEN")
    if not token:
        raise RuntimeError("APIFY_TOKEN is not set in .env")

    client = ApifyClient(token)
    actor = actor_for(source)
    run = client.actor(actor).call(run_input=build_run_input(source, url))  # waits until done
    if run is None:  # the newer apify-client can return None if the run never finished
        raise RuntimeError("Apify run did not finish")
    # The newer apify-client returns objects, so we read attributes (run.id),
    # not dictionary keys (run["id"]).
    items = client.dataset(run.default_dataset_id).list_items().items       # the results

    # 4. Save the untouched results, and stamp the time
    now = datetime.now(timezone.utc).isoformat()
    snapshot[source] = {"fetched_at": now, "actor": actor, "items": items}
    (
        db.table("restaurants")
        .update(
            {
                "raw_snapshot": snapshot,
                "snapshot_fetched_at": now,
                "apify_run_id": run.id,
            }
        )
        .eq("id", restaurant["id"])
        .execute()
    )
    return {"cached": False, "fetched_at": now, "item_count": len(items)}