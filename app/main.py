"""
MarginBack — FastAPI app (app/main.py)

Routes:
  1. GET /r/{slug}                                      Live QR redirect + bot-filtered scan logging.
  2. GET /audit/{slug}                                  DB-backed 1-page audit using stored direct/app rates.
  3. GET /preview/audit                                   Local sample audit (disabled in production).
  4. GET /health                                          Railway health check.
  5. GET /admin/ping                                      Admin auth check.
  6. GET /admin/restaurants/{slug}/rates                  Read stored direct & platform rates.
  7. PUT /admin/restaurants/{slug}/rates                  Upsert direct & platform rates + history log.
  8. GET /admin/restaurants/{slug}/rates/history          Read append-only rate history log.
  9. GET /admin/restaurants/{slug}/scans                  Read privacy-safe QR scan summary.
  10. POST /admin/restaurants/{slug}/collect              Apify snapshot collector (admin only).
  11. POST /admin/restaurants/{slug}/parse                Parse Uber Eats snapshot into DB rows.
  12. POST /admin/restaurants/{slug}/sync-direct          Free direct-menu extractor + DB sync.
"""

import base64
import hashlib
import io
import os
import re
import secrets
import threading
import time
from collections import Counter, defaultdict, deque
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

import qrcode
from dotenv import load_dotenv
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from qrcode.constants import ERROR_CORRECT_Q

load_dotenv()

# ---------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------
ENV = os.getenv("ENV", "development")
IS_PROD = ENV == "production"
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "https://marginback.ca").rstrip("/")
SCAN_SALT = os.getenv("SCAN_SALT", "dev-only-change-me")

BASE_DIR = Path(__file__).resolve().parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["money"] = lambda v: f"${v:,.2f}"
templates.env.filters["money0"] = lambda v: f"${v:,.0f}"

app = FastAPI(
    title="MarginBack",
    docs_url=None if IS_PROD else "/docs",
    redoc_url=None if IS_PROD else "/redoc",
    openapi_url=None if IS_PROD else "/openapi.json",
)

# ---------------------------------------------------------------------
# Lightweight in-memory sliding-window rate limiter
# (Per-instance; fine for a single Railway replica, no extra deps.)
# ---------------------------------------------------------------------
class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(bucket[0] + window_seconds - now) + 1)
                return False, retry_after
            bucket.append(now)
            return True, 0


_rate_limiter = RateLimiter()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def rate_limit_redirect(request: Request):
    ip = _client_ip(request)
    allowed, retry_after = _rate_limiter.check(f"qr:{ip}", limit=120, window_seconds=60)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many redirect requests",
            headers={"Retry-After": str(retry_after)},
        )


def rate_limit_admin(request: Request):
    ip = _client_ip(request)
    allowed, retry_after = _rate_limiter.check(f"admin:{ip}", limit=60, window_seconds=60)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many admin requests",
            headers={"Retry-After": str(retry_after)},
        )


# ---------------------------------------------------------------------
# Supabase client
# ---------------------------------------------------------------------
_db = None


def get_db():
    global _db
    if _db is None:
        url = os.getenv("SUPABASE_URL")
        key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        if not url or not key:
            raise HTTPException(status_code=503, detail="Database not configured")
        from supabase import create_client

        _db = create_client(url, key)
    return _db


# ---------------------------------------------------------------------
# Admin guard
# ---------------------------------------------------------------------
def require_admin(x_admin_key: str = Header(default="")):
    expected = os.getenv("ADMIN_API_KEY", "")
    if not expected or not secrets.compare_digest(
        x_admin_key.encode(), expected.encode()
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------------------------------------------------------------------
# Bot filtering & URL safety
# ---------------------------------------------------------------------
BOT_MARKERS = (
    "whatsapp",
    "slack",
    "facebookexternalhit",
    "facebot",
    "twitterbot",
    "telegrambot",
    "discordbot",
    "linkedinbot",
    "skypeuripreview",
    "applebot",
    "embedly",
    "preview",
    "bot",
    "crawler",
    "spider",
    "curl",
    "python-requests",
    "headless",
)


def is_bot(user_agent: str) -> bool:
    ua = (user_agent or "").lower()
    if not ua:
        return True
    return any(marker in ua for marker in BOT_MARKERS)


def is_safe_url(url: str) -> bool:
    try:
        parts = urlparse(url or "")
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


# ---------------------------------------------------------------------
# Scan logging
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
    except Exception as exc:
        print(f"[qr_scans] insert failed: {exc}")


SLUG_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


@app.api_route(
    "/r/{slug}",
    methods=["GET", "HEAD"],
    dependencies=[Depends(rate_limit_redirect)],
)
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
    if not is_safe_url(target):
        raise HTTPException(status_code=404)

    user_agent = request.headers.get("user-agent", "")
    if request.method == "GET" and not is_bot(user_agent):
        ip = _client_ip(request)
        background_tasks.add_task(
            log_scan,
            restaurant["id"],
            user_agent,
            request.headers.get("referer", ""),
            ip,
        )

    return RedirectResponse(target, status_code=302)


# ---------------------------------------------------------------------
# QR code -> PNG data URI
# ---------------------------------------------------------------------
def make_qr_data_uri(url: str) -> str:
    qr = qrcode.QRCode(
        error_correction=ERROR_CORRECT_Q,
        box_size=12,
        border=4,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#14232b", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


# ---------------------------------------------------------------------
# Audit math
# ---------------------------------------------------------------------
PLATFORMS = {
    "uber_eats": ("Uber Eats", 0.30),
    "doordash": ("DoorDash", 0.25),
    "skip": ("SkipTheDishes", 0.25),
}
CARD_PCT = 0.029
CARD_FLAT = 0.30


def processing_fee(
    amount: float,
    card_pct: float = CARD_PCT,
    card_flat: float = CARD_FLAT,
) -> float:
    return round(amount * card_pct + card_flat, 2)


def build_audit_context(
    restaurant: dict,
    monthly_orders: dict,
    avg_order: float = 40.0,
    shift_pct: float = 0.30,
    platform_rates: dict[str, float] | None = None,
    direct_pct: float = CARD_PCT,
    direct_flat: float = CARD_FLAT,
    rate_source: str = "estimated",
) -> dict:
    effective_rates = {
        key: (
            platform_rates[key]
            if platform_rates and platform_rates.get(key) is not None
            else default_rate
        )
        for key, (_, default_rate) in PLATFORMS.items()
    }

    platforms = []
    total_orders = 0
    total_commission = 0.0
    for key, (label, _) in PLATFORMS.items():
        rate = float(effective_rates[key])
        orders = int(monthly_orders.get(key, 0))
        fee = round(avg_order * rate, 2)
        platforms.append(
            {
                "label": label,
                "rate_pct": round(rate * 100, 1),
                "orders": orders,
                "fee": fee,
                "keep": round(avg_order - fee, 2),
            }
        )
        total_orders += orders
        total_commission += orders * fee

    monthly_sales = total_orders * avg_order
    blended_rate = total_commission / monthly_sales if monthly_sales else 0.0

    app_fee = round(avg_order * blended_rate, 2)
    direct_fee = processing_fee(avg_order, card_pct=direct_pct, card_flat=direct_flat)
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
            "fee_label": f"{direct_pct * 100:.2f}% + {round(direct_flat * 100)}¢ card fee",
            "rate_source": rate_source,
        },
        "order": {
            "amount": avg_order,
            "blended_pct": round(blended_rate * 100, 1),
            "app_fee": app_fee,
            "app_keep": round(avg_order - app_fee, 2),
            "app_fee_width": round(app_fee / avg_order * 100, 1) if avg_order else 0.0,
            "direct_fee": direct_fee,
            "direct_keep": round(avg_order - direct_fee, 2),
            "direct_fee_width": round(direct_fee / avg_order * 100, 1) if avg_order else 0.0,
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


SAMPLE_RESTAURANT = {
    "name": "The Willow Table",
    "slug": "willow-table",
    "address": "123 Colborne St, Brantford, ON",
    "is_sample": True,
}
SAMPLE_MONTHLY_ORDERS = {"uber_eats": 60, "doordash": 50, "skip": 40}


@app.get("/preview/audit", response_class=HTMLResponse)
def preview_audit(request: Request):
    if IS_PROD:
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

    from app.rates import get_restaurant_rates

    rates = get_restaurant_rates(db, slug)

    items_resp = (
        db.table("menu_items")
        .select("id, name, category, direct_price, is_available")
        .eq("restaurant_id", restaurant["id"])
        .eq("is_available", True)
        .execute()
    )
    menu_items = items_resp.data or []

    direct_prices = [
        float(r["direct_price"])
        for r in menu_items
        if r.get("direct_price") is not None
    ]
    avg_order = (
        round(sum(direct_prices) / len(direct_prices), 2)
        if direct_prices
        else float(rates["avg_order_cad"])
    )

    monthly_orders = {
        "uber_eats": int(rates.get("monthly_uber_orders") or 0),
        "doordash": int(rates.get("monthly_dd_orders") or 0),
        "skip": int(rates.get("monthly_skip_orders") or 0),
    }
    if sum(monthly_orders.values()) == 0:
        monthly_orders = dict(SAMPLE_MONTHLY_ORDERS)

    platform_rates = {
        "uber_eats": rates.get("uber_eats_pct"),
        "doordash": rates.get("doordash_pct"),
        "skip": rates.get("skip_pct"),
    }

    context = build_audit_context(
        restaurant=restaurant,
        monthly_orders=monthly_orders,
        avg_order=avg_order,
        platform_rates=platform_rates,
        direct_pct=float(rates["direct_pct"]),
        direct_flat=float(rates["direct_flat_cad"]),
        rate_source=rates.get("rate_source", "estimated"),
    )
    context["menu_item_count"] = len(menu_items)
    context["priced_direct_count"] = len(direct_prices)
    context["menu_items"] = menu_items[:25]

    return templates.TemplateResponse(request, "audit_1page.html", context)


# ---------------------------------------------------------------------
# Utility, scan & rate routes (admin routes rate-limited + guarded)
# ---------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.get(
    "/admin/ping",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_ping():
    return {"admin": True}


def _fetch_qr_scans(db, restaurant_id: str) -> tuple[list[dict], str]:
    last_exc: Exception | None = None
    for order_col in ("scanned_at", "created_at", "id"):
        try:
            scans_resp = (
                db.table("qr_scans")
                .select("*")
                .eq("restaurant_id", restaurant_id)
                .order(order_col, desc=True)
                .limit(1000)
                .execute()
            )
            return scans_resp.data or [], order_col
        except Exception as exc:
            last_exc = exc
            msg = str(exc).lower()
            if "42703" in msg or ("column" in msg and "does not exist" in msg):
                continue
            raise
    if last_exc is not None:
        raise last_exc
    return [], "id"


@app.get(
    "/admin/restaurants/{slug}/scans",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_get_scans_summary(slug: str, limit: int = Query(default=20, ge=1, le=200)):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)

    db = get_db()
    rest_resp = (
        db.table("restaurants")
        .select("id, name, slug")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if not rest_resp.data:
        raise HTTPException(status_code=404, detail="restaurant not found")

    restaurant = rest_resp.data[0]
    rows, ordered_by = _fetch_qr_scans(db, restaurant["id"])

    unique_hashes = {r["ip_hash"] for r in rows if r.get("ip_hash")}
    referer_counts = Counter(
        (r.get("referer") or "direct").strip() or "direct" for r in rows
    )
    ua_counts = Counter(
        (r.get("user_agent") or "unknown").strip()[:80] or "unknown" for r in rows
    )

    recent = [
        {
            "id": r.get("id"),
            "timestamp": r.get("created_at") or r.get("scanned_at"),
            "referer": r.get("referer") or "direct",
            "ip_hash_prefix": (r.get("ip_hash") or "")[:10],
        }
        for r in rows[:limit]
    ]

    return {
        "slug": restaurant["slug"],
        "restaurant_name": restaurant["name"],
        "ordered_by": ordered_by,
        "total_scans": len(rows),
        "unique_visitors": len(unique_hashes),
        "sample_window": len(rows),
        "top_referers": [
            {"referer": k, "count": v} for k, v in referer_counts.most_common(10)
        ],
        "top_user_agents": [
            {"user_agent": k, "count": v} for k, v in ua_counts.most_common(10)
        ],
        "recent_scans": recent,
    }


class RatesUpsertRequest(BaseModel):
    direct_pct: float = Field(default=0.029, ge=0.0, le=0.50)
    direct_flat_cad: float = Field(default=0.30, ge=0.0, le=10.00)
    uber_eats_pct: float | None = Field(default=0.30, ge=0.0, le=0.60)
    doordash_pct: float | None = Field(default=0.25, ge=0.0, le=0.60)
    skip_pct: float | None = Field(default=0.25, ge=0.0, le=0.60)
    avg_order_cad: float = Field(default=40.0, gt=0.0, le=1000.0)
    monthly_uber_orders: int = Field(default=0, ge=0)
    monthly_dd_orders: int = Field(default=0, ge=0)
    monthly_skip_orders: int = Field(default=0, ge=0)
    rate_source: Literal["estimated", "owner_submitted", "invoice_verified"] = "owner_submitted"
    notes: str | None = Field(default=None, max_length=500)


@app.get(
    "/admin/restaurants/{slug}/rates",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_get_rates(slug: str):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)
    from app.rates import get_restaurant_rates

    try:
        return get_restaurant_rates(get_db(), slug)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")


@app.put(
    "/admin/restaurants/{slug}/rates",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_put_rates(slug: str, body: RatesUpsertRequest):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)
    from app.rates import upsert_restaurant_rates

    try:
        return upsert_restaurant_rates(get_db(), slug, body.model_dump())
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")


@app.get(
    "/admin/restaurants/{slug}/rates/history",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_get_rates_history(slug: str, limit: int = Query(default=25, ge=1, le=200)):
    if len(slug) > 60 or not SLUG_PATTERN.match(slug):
        raise HTTPException(status_code=404)

    db = get_db()
    rest_resp = (
        db.table("restaurants")
        .select("id")
        .eq("slug", slug)
        .limit(1)
        .execute()
    )
    if not rest_resp.data:
        raise HTTPException(status_code=404, detail="restaurant not found")

    restaurant_id = rest_resp.data[0]["id"]
    hist_resp = (
        db.table("restaurant_rate_history")
        .select(
            "id, restaurant_id, direct_pct, direct_flat_cad, "
            "uber_eats_pct, doordash_pct, skip_pct, rate_source, recorded_at"
        )
        .eq("restaurant_id", restaurant_id)
        .order("recorded_at", desc=True)
        .limit(limit)
        .execute()
    )
    history = hist_resp.data or []
    return {
        "slug": slug,
        "restaurant_id": restaurant_id,
        "count": len(history),
        "history": history,
    }


# ---------------------------------------------------------------------
# Data collection & sync routes (admin only + rate-limited)
# ---------------------------------------------------------------------
class CollectRequest(BaseModel):
    source: str
    url: str
    force: bool = False


@app.post(
    "/admin/restaurants/{slug}/collect",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_collect(slug: str, body: CollectRequest):
    if not is_safe_url(body.url) or not body.url.startswith("https://"):
        raise HTTPException(status_code=422, detail="url must be https")
    from app.collect import DEFAULT_ACTORS, collect_snapshot

    if body.source not in DEFAULT_ACTORS:
        raise HTTPException(status_code=422, detail="unsupported source")
    try:
        return collect_snapshot(get_db(), slug, body.source, body.url, body.force)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")


@app.post(
    "/admin/restaurants/{slug}/parse",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_parse(slug: str):
    from app.parse import save_uber_menu

    try:
        return save_uber_menu(get_db(), slug)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


class DirectSyncRequest(BaseModel):
    url: str
    force: bool = False


@app.post(
    "/admin/restaurants/{slug}/sync-direct",
    dependencies=[Depends(rate_limit_admin), Depends(require_admin)],
)
def admin_sync_direct(slug: str, body: DirectSyncRequest):
    if not is_safe_url(body.url) or not body.url.startswith("https://"):
        raise HTTPException(status_code=422, detail="url must be https")
    from app.direct_sync import sync_direct_menu

    try:
        return sync_direct_menu(get_db(), slug, body.url, force=body.force)
    except LookupError:
        raise HTTPException(status_code=404, detail="restaurant not found")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"direct sync failed: {exc}")
