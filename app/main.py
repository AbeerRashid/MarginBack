"""
MarginBack — FastAPI starter (app/main.py)

What this file does today:
  1. GET /r/{slug}                              Live QR redirect. Looks up the restaurant in Supabase,
                                                  logs the scan (skipping link-preview bots), redirects.
  2. GET /audit/{slug}                          DB-backed 1-page audit rendered from Supabase
                                                  restaurants, menu_items, and platform_prices.
  3. GET /preview/audit                           Local-only page that renders templates/audit_1page.html
                                                  with sample Brantford data. No database needed.
  4. GET /health                                  Simple "am I alive" check for Railway.
  5. GET /admin/ping                              Example of an endpoint protected by ADMIN_API_KEY.
  6. POST /admin/restaurants/{slug}/collect       Apify snapshot collector (admin only).
  7. POST /admin/restaurants/{slug}/parse         Parse Uber Eats snapshot into menu_items + platform_prices.
  8. POST /admin/restaurants/{slug}/sync-direct   Free direct-website menu extractor + Supabase sync.

Run locally (from the project root, in Git Bash):
    uvicorn app.main:app --reload
Then open http://localhost:8000/preview/audit
"""

import base64
import hashlib
import io
import os
import re
import secrets
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

import qrcode
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from qrcode.constants import ERROR_CORRECT_Q

load_dotenv()  # reads .env into environment variables

# ---------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------
ENV = os.getenv("ENV", "development")          # set ENV=production on Railway
IS_PROD = ENV == "production"
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://marginback.ca").rstrip("/")
SCAN_SALT = os.getenv("SCAN_SALT", "dev-only-change-me")  # used to hash IPs

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
# Small helpers so the template can write {{ 12.5 | money }} -> $12.50
templates.env.filters["money"] = lambda v: f"${v:,.2f}"
templates.env.filters["money0"] = lambda v: f"${v:,.0f}"

# In production we hide the auto-generated API docs completely.
app = FastAPI(
    title="MarginBack",
    docs_url=None if IS_PROD else "/docs",
    redoc_url=None if IS_PROD else "/redoc",
    openapi_url=None if IS_PROD else "/openapi.json",
)


# ---------------------------------------------------------------------
# Supabase client (created on first use, so the preview page works
# even before you have set up Supabase)
# ---------------------------------------------------------------------
_db = None


def get_db():
    global _db
    if _db is None:
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")  # server-side only!
        if not url or not key:
            raise HTTPException(status_code=503, detail="Database not configured")
        from supabase import create_client  # imported here on purpose

        _db = create_client(url, key)
    return _db


# ---------------------------------------------------------------------
# Admin guard: callers must send the header  X-Admin-Key: <ADMIN_API_KEY>
# ---------------------------------------------------------------------
def require_admin(x_admin_key: str = Header(default="")):
    expected = os.getenv("ADMIN_API_KEY", "")
    # compare_digest avoids timing attacks; an unset key locks everything out
    if not expected or not secrets.compare_digest(
        x_admin_key.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------------------------------------------------------------------
# Bot filtering
# Link previews (WhatsApp, iMessage, Slack...) fetch the URL when someone
# pastes it, which would look like a scan. We skip logging those.
# This is a best-effort filter: it catches the common bots, not every one.
# ---------------------------------------------------------------------
BOT_MARKERS = (
    "whatsapp",
    "slack",                # Slackbot, Slack-ImgProxy
    "facebookexternalhit",  # iMessage previews often identify this way
    "facebot",
    "twitterbot",
    "telegrambot",
    "discordbot",
    "linkedinbot",
    "skypeuripreview",
    "applebot",
    "embedly",
    "preview",
    "bot",                  # googlebot, bingbot, etc.
    "crawler",
    "spider",
    "curl",
    "python-requests",
    "headless",
)


def is_bot(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    if not ua:  # real phone browsers always send a user agent
        return True
    return any(marker in ua for marker in BOT_MARKERS)


def is_safe_url(url: str) -> bool:
    """Only plain http(s) URLs with a host are allowed as redirect targets."""
    try:
        parts = urlparse(url or "")
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


# ---------------------------------------------------------------------
# Scan logging (runs AFTER the redirect is sent, so customers never wait)
# ---------------------------------------------------------------------
def log_scan(restaurant_id: str, user_agent: str, referer: str, ip: str):
    ip_hash = hashlib.sha256(f"{SCAN_SALT}:{ip}".encode()).hexdigest()
    try:
        get_db().table("qr_scans").insert(
            {
                "restaurant_id": restaurant_id,
                "user_agent": user_agent[:500],
                "referer": referer[:500],
                "ip_hash": ip_hash,
            }
        ).execute()
    except Exception as exc:  # logging must never break the customer's redirect
        print(f"[qr_scans] insert failed: {exc}")


SLUG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


# NOTE: plain `def` (not `async def`) on purpose. The Supabase client is
# synchronous, and FastAPI runs plain `def` routes in a thread pool, so one
# slow database call can't freeze the whole server.
@app.api_route("/r/{slug}", methods=["GET", "HEAD"])
def qr_redirect(slug: str, request: Request, background_tasks: BackgroundTasks):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)

    result = (
        get_db()
        .table("restaurants")
        .select("id, direct_url")
        .eq("slug", slug)
        .eq("is_active", True)
        .limit(1)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=404)

    restaurant = result.data[0]
    target = restaurant["direct_url"]
    if not is_safe_url(target):  # second lock, on top of the database check
        raise HTTPException(status_code=404)

    user_agent = request.headers.get("user-agent", "")
    # HEAD requests are probes, not scans; bots are filtered out
    if request.method == "GET" and not is_bot(user_agent):
        forwarded = request.headers.get("x-forwarded-for", "")  # Railway proxy
        ip = forwarded.split(",")[0].strip() or (
            request.client.host if request.client else ""
        )
        background_tasks.add_task(
            log_scan,
            restaurant["id"],
            user_agent,
            request.headers.get("referer", ""),
            ip,
        )

    # 302 (not 301) so browsers never cache it: every scan hits us and
    # we can change or pause the destination at any time.
    return RedirectResponse(target, status_code=302)


# ---------------------------------------------------------------------
# QR code -> PNG data URI (embedded straight into the HTML, no file needed)
# ---------------------------------------------------------------------
def make_qr_data_uri(url: str) -> str:
    qr = qrcode.QRCode(
        error_correction=ERROR_CORRECT_Q,  # still scans if slightly smudged
        box_size=12,                        # high pixel count = sharp in print
        border=4,                           # the "quiet zone" scanners require
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#14232b", back_color="white")  # uses Pillow
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


# ---------------------------------------------------------------------
# Audit math
# ---------------------------------------------------------------------
# ASSUMED commission rates for the sample. Real rates depend on each
# restaurant's plan, so later these will be editable per restaurant.
PLATFORMS = {
    "uber_eats": ("Uber Eats", 0.30),
    "doordash": ("DoorDash", 0.25),
    "skip": ("SkipTheDishes", 0.25),
}
CARD_PCT = 0.029    # card processing on a direct order: 2.9%
CARD_FLAT = 0.30    # plus 30 cents


def processing_fee(amount: float) -> float:
    return round(amount * CARD_PCT + CARD_FLAT, 2)


def build_audit_context(
    restaurant: dict,
    monthly_orders: dict,
    avg_order: float = 40.0,
    shift_pct: float = 0.30,
) -> dict:
    """Turn a few inputs into every number the audit template shows."""
    platforms = []
    total_orders = 0
    total_commission = 0.0
    for key, (label, rate) in PLATFORMS.items():
        orders = monthly_orders.get(key, 0)
        fee = round(avg_order * rate, 2)
        platforms.append(
            {
                "label": label,
                "rate_pct": round(rate * 100),
                "orders": orders,
                "fee": fee,
                "keep": round(avg_order - fee, 2),
            }
        )
        total_orders += orders
        total_commission += orders * fee

    monthly_sales = total_orders * avg_order
    blended_rate = total_commission / monthly_sales if monthly_sales else 0.0

    # The $40 order breakdown uses the blended (average) commission
    app_fee = round(avg_order * blended_rate, 2)
    direct_fee = processing_fee(avg_order)
    recovered = round(app_fee - direct_fee, 2)

    shifted_orders = round(total_orders * shift_pct)
    monthly_recovered = round(shifted_orders * recovered, 2)

    short_url = f"{PUBLIC_BASE_URL}/r/{restaurant['slug']}"
    return {
        "r": restaurant,
        "platforms": platforms,
        "direct": {
            "fee": direct_fee,
            "keep": round(avg_order - direct_fee, 2),
            "fee_label": "2.9% + 30¢ card fee",
        },
        "order": {
            "amount": avg_order,
            "blended_pct": round(blended_rate * 100),
            "app_fee": app_fee,
            "app_keep": round(avg_order - app_fee, 2),
            "app_fee_width": round(app_fee / avg_order * 100, 1),
            "direct_fee": direct_fee,
            "direct_keep": round(avg_order - direct_fee, 2),
            "direct_fee_width": round(direct_fee / avg_order * 100, 1),
            "recovered": recovered,
        },
        "scenario": {
            "orders": total_orders,
            "monthly_sales": monthly_sales,
            "monthly_leak": round(total_commission, 2),
            "annual_leak": round(total_commission * 12, 2),
            "shift_pct": round(shift_pct * 100),
            "shifted_orders": shifted_orders,
            "monthly_recovered": monthly_recovered,
            "annual_recovered": round(monthly_recovered * 12, 2),
        },
        "short_url": short_url,
        "qr_data_uri": make_qr_data_uri(short_url),
        "today": date.today().strftime("%B %d, %Y").replace(" 0", " "),
    }


# Fictional sample restaurant so we can judge the design before Apify exists
SAMPLE_RESTAURANT = {
    "name": "The Willow Table",
    "slug": "willow-table",
    "address": "123 Colborne St, Brantford, ON",
    "is_sample": True,
}
SAMPLE_MONTHLY_ORDERS = {"uber_eats": 60, "doordash": 50, "skip": 40}


@app.get("/preview/audit", response_class=HTMLResponse)
def preview_audit(request: Request):
    if IS_PROD:  # local design tool only
        raise HTTPException(status_code=404)
    context = build_audit_context(SAMPLE_RESTAURANT, SAMPLE_MONTHLY_ORDERS)
    return templates.TemplateResponse(request, "audit_1page.html", context)


@app.get("/audit/{slug}", response_class=HTMLResponse)
def live_audit(slug: str, request: Request):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)

    db = get_db()
    rest_resp = (
        db.table("restaurants")
        .select("id, name, slug, address, city, website_url, direct_url, is_active")
        .eq("slug", slug)
        .eq("is_active", True)
        .limit(1)
        .execute()
    )
    if not rest_resp.data:
        raise HTTPException(status_code=404, detail="restaurant not found")

    restaurant = rest_resp.data[0]
    restaurant["is_sample"] = False

    items_resp = (
        db.table("menu_items")
        .select("id, name, category, direct_price, is_available")
        .eq("restaurant_id", restaurant["id"])
        .eq("is_available", True)
        .execute()
    )
    menu_items = items_resp.data or []

    item_ids = [row["id"] for row in menu_items if row.get("id")]
    prices_by_item: dict[str, dict[str, float]] = {}
    if item_ids:
        prices_resp = (
            db.table("platform_prices")
            .select("menu_item_id, platform, price")
            .in_("menu_item_id", item_ids)
            .execute()
        )
        for p in prices_resp.data or []:
            prices_by_item.setdefault(p["menu_item_id"], {})[p["platform"]] = float(p["price"])

    direct_prices = [
        float(r["direct_price"])
        for r in menu_items
        if r.get("direct_price") is not None
    ]
    spreads: list[float] = []
    for row in menu_items:
        d_price = row.get("direct_price")
        if d_price is None:
            continue
        p_map = prices_by_item.get(row["id"], {})
        for app_key in ("uber_eats", "doordash", "skip"):
            if app_key in p_map:
                spreads.append(round(p_map[app_key] - float(d_price), 2))

    avg_order = round(sum(direct_prices) / len(direct_prices), 2) if direct_prices else 40.0

    # Fallback to SAMPLE_MONTHLY_ORDERS until per-restaurant volume rows exist
    monthly_orders = dict(SAMPLE_MONTHLY_ORDERS)
    context = build_audit_context(
        restaurant=restaurant,
        monthly_orders=monthly_orders,
        avg_order=avg_order,
    )
    context["menu_item_count"] = len(menu_items)
    context["priced_direct_count"] = len(direct_prices)
    context["avg_menu_markup"] = round(sum(spreads) / len(spreads), 2) if spreads else None
    context["menu_items"] = menu_items[:25]

    return templates.TemplateResponse(request, "audit_1page.html", context)


# ---------------------------------------------------------------------
# Utility routes
# ---------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/admin/ping", dependencies=[Depends(require_admin)])
def admin_ping():
    return {"admin": True}


# ---------------------------------------------------------------------
# Data collection (admin only, because it spends Apify money)
# Example call (Git Bash):
#   curl -X POST localhost:8000/admin/restaurants/willow-table/collect \
#     -H "X-Admin-Key: YOUR_ADMIN_API_KEY" -H "Content-Type: application/json" \
#     -d '{"source":"uber_eats","url":"https://www.ubereats.com/store/..."}'
# ---------------------------------------------------------------------
class CollectRequest(BaseModel):
    source: str              # "uber_eats" for now
    url: str                 # the restaurant's page on that app
    force: bool = False      # True = skip the cache and re-scrape


@app.post("/admin/restaurants/{slug}/collect", dependencies=[Depends(require_admin)])
def admin_collect(slug: str, body: CollectRequest):
    # Only plain https links, and only sources we have an actor for
    if not is_safe_url(body.url) or not body.url.startswith("https://"):
        raise HTTPException(status_code=422, detail="url must be https")
    from app.collect import DEFAULT_ACTORS, collect_snapshot  # lazy import

    if body.source not in DEFAULT_ACTORS:
        raise HTTPException(status_code=422, detail="unsupported source")
    try:
        return collect_snapshot(get_db(), slug, body.source, body.url, body.force)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")


# Turns the saved raw snapshot into menu_items + platform_prices rows (free: no Apify call)
@app.post("/admin/restaurants/{slug}/parse", dependencies=[Depends(require_admin)])
def admin_parse(slug: str):
    from app.parse import save_uber_menu  # lazy import

    try:
        return save_uber_menu(get_db(), slug)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# Free direct-website menu pull + snapshot cache + menu_items.direct_price upsert
class DirectSyncRequest(BaseModel):
    url: str                 # restaurant's own website / direct ordering URL
    force: bool = False      # True = re-sync even if HTML hash matches


@app.post("/admin/restaurants/{slug}/sync-direct", dependencies=[Depends(require_admin)])
def admin_sync_direct(slug: str, body: DirectSyncRequest):
    if not is_safe_url(body.url) or not body.url.startswith("https://"):
        raise HTTPException(status_code=422, detail="url must be https")
    from app.direct_sync import sync_direct_menu  # lazy import

    try:
        return sync_direct_menu(get_db(), slug, body.url, force=body.force)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"direct sync failed: {exc}")
