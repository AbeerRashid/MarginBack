#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------
# MarginBack — Railway Smoke Test (Git Bash)
# Location: MarginBack/smoke_test_railway.sh (project root)
# Usage:
#   BASE_URL="https://your-app.up.railway.app" \
#   ADMIN_API_KEY="your-key" \
#   SLUG="willow-table" \
#   DIRECT_URL="https://example.com/menu" \
#   UBER_URL="https://www.ubereats.com/ca/store/your-store" \
#   RUN_APIFY=0 \
#   bash smoke_test_railway.sh
# ---------------------------------------------------------------------

BASE_URL="${BASE_URL:-https://marginback.ca}"
BASE_URL="${BASE_URL%/}"
SLUG="${SLUG:-willow-table}"
DIRECT_URL="${DIRECT_URL:-}"
UBER_URL="${UBER_URL:-}"
RUN_APIFY="${RUN_APIFY:-0}"
FORCE_SYNC="${FORCE_SYNC:-0}"

if [[ -z "${ADMIN_API_KEY:-}" ]]; then
  echo "ERROR: ADMIN_API_KEY is required." >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

pass() { echo "[PASS] $*"; }
warn() { echo "[WARN] $*"; }
fail() { echo "[FAIL] $*" >&2; exit 1; }

check_status() {
  local name="$1"
  local expected="$2"
  local actual="$3"
  local body_file="$4"
  if [[ "$actual" != "$expected" ]]; then
    echo "--- $name response (HTTP $actual) ---" >&2
    cat "$body_file" >&2 || true
    echo "" >&2
    fail "$name expected HTTP $expected, got HTTP $actual"
  fi
  pass "$name (HTTP $actual)"
}

echo "Target: $BASE_URL | Slug: $SLUG"
echo "------------------------------------------------------------"

# 1. Health check
BODY="$TMP_DIR/health.json"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" "$BASE_URL/health")
check_status "GET /health" "200" "$CODE" "$BODY"
cat "$BODY"; echo ""

# 2. Admin auth negative check (must reject missing/bad key)
BODY="$TMP_DIR/ping_bad.json"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
  -H "X-Admin-Key: invalid-key" \
  "$BASE_URL/admin/ping")
check_status "GET /admin/ping (unauthorized)" "401" "$CODE" "$BODY"

# 3. Admin auth positive check
BODY="$TMP_DIR/ping_ok.json"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  "$BASE_URL/admin/ping")
check_status "GET /admin/ping (authorized)" "200" "$CODE" "$BODY"
cat "$BODY"; echo ""

# 4. PUT /admin/restaurants/{slug}/rates
BODY="$TMP_DIR/rates_put.json"
RATES_PAYLOAD='{
  "direct_pct": 0.029,
  "direct_flat_cad": 0.30,
  "uber_eats_pct": 0.30,
  "doordash_pct": 0.25,
  "skip_pct": 0.22,
  "avg_order_cad": 40.0,
  "monthly_uber_orders": 60,
  "monthly_dd_orders": 50,
  "monthly_skip_orders": 40,
  "rate_source": "owner_submitted",
  "notes": "Railway smoke test baseline"
}'
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
  -X PUT "$BASE_URL/admin/restaurants/$SLUG/rates" \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d "$RATES_PAYLOAD")
check_status "PUT /admin/restaurants/$SLUG/rates" "200" "$CODE" "$BODY"
cat "$BODY"; echo ""

# 5. GET /admin/restaurants/{slug}/rates (verify persistence)
BODY="$TMP_DIR/rates_get.json"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  "$BASE_URL/admin/restaurants/$SLUG/rates")
check_status "GET /admin/restaurants/$SLUG/rates" "200" "$CODE" "$BODY"
grep -q '"monthly_uber_orders":60\|"monthly_uber_orders": 60' "$BODY" \
  || fail "GET /rates did not reflect updated monthly_uber_orders"
pass "GET /rates persistence verified"

# 5b. GET /admin/restaurants/{slug}/rates/history (verify append-only audit log)
BODY="$TMP_DIR/rates_history.json"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  "$BASE_URL/admin/restaurants/$SLUG/rates/history?limit=5")
check_status "GET /admin/restaurants/$SLUG/rates/history" "200" "$CODE" "$BODY"
grep -q '"history":\s*\[[^]]' "$BODY" \
  || fail "GET /rates/history returned an empty history list"
pass "GET /rates/history entry verified"
cat "$BODY"; echo ""

# 6. POST /admin/restaurants/{slug}/sync-direct (free direct extractor)
if [[ -n "$DIRECT_URL" ]]; then
  BODY="$TMP_DIR/sync_direct.json"
  FORCE_BOOL="false"
  [[ "$FORCE_SYNC" == "1" ]] && FORCE_BOOL="true"
  CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
    -X POST "$BASE_URL/admin/restaurants/$SLUG/sync-direct" \
    -H "X-Admin-Key: $ADMIN_API_KEY" \
    -H "Content-Type: application/json" \
    -d "{\"url\":\"$DIRECT_URL\",\"force\":$FORCE_BOOL}")
  check_status "POST /admin/restaurants/$SLUG/sync-direct" "200" "$CODE" "$BODY"
  cat "$BODY"; echo ""
else
  warn "Skipping /sync-direct (set DIRECT_URL=https://... to run)"
fi

# 7. Optional Apify /collect + /parse (guarded to prevent accidental spend)
if [[ "$RUN_APIFY" == "1" ]]; then
  if [[ -z "$UBER_URL" ]]; then
    fail "RUN_APIFY=1 requires UBER_URL=https://www.ubereats.com/..."
  fi
  BODY="$TMP_DIR/collect.json"
  FORCE_BOOL="false"
  [[ "$FORCE_SYNC" == "1" ]] && FORCE_BOOL="true"
  CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
    -X POST "$BASE_URL/admin/restaurants/$SLUG/collect" \
    -H "X-Admin-Key: $ADMIN_API_KEY" \
    -H "Content-Type: application/json" \
    -d "{\"source\":\"uber_eats\",\"url\":\"$UBER_URL\",\"force\":$FORCE_BOOL}")
  check_status "POST /admin/restaurants/$SLUG/collect" "200" "$CODE" "$BODY"
  cat "$BODY"; echo ""

  BODY="$TMP_DIR/parse.json"
  CODE=$(curl -sS -o "$BODY" -w "%{http_code}" \
    -X POST "$BASE_URL/admin/restaurants/$SLUG/parse" \
    -H "X-Admin-Key: $ADMIN_API_KEY")
  if [[ "$CODE" == "200" ]]; then
    pass "POST /admin/restaurants/$SLUG/parse (HTTP 200)"
    cat "$BODY"; echo ""
  elif [[ "$CODE" == "422" ]]; then
    warn "POST /parse returned HTTP 422 (likely 0 items in snapshot): $(cat "$BODY")"
  else
    check_status "POST /admin/restaurants/$SLUG/parse" "200" "$CODE" "$BODY"
  fi
else
  warn "Skipping /collect and /parse (set RUN_APIFY=1 and UBER_URL=... to run)"
fi

# 8. DB-backed /audit/{slug} HTML render check
BODY="$TMP_DIR/audit.html"
CODE=$(curl -sS -o "$BODY" -w "%{http_code}" "$BASE_URL/audit/$SLUG")
check_status "GET /audit/$SLUG" "200" "$CODE" "$BODY"
grep -qi "html" "$BODY" || fail "GET /audit/$SLUG did not return HTML"
pass "GET /audit/$SLUG HTML payload verified ($(wc -c < "$BODY") bytes)"

# 9. QR redirect checks: HEAD probe, bot UA, and real mobile GET
HDR_HEAD="$TMP_DIR/r_head.hdr"
CODE=$(curl -sS -D "$HDR_HEAD" -o /dev/null -w "%{http_code}" -I "$BASE_URL/r/$SLUG")
check_status "HEAD /r/$SLUG" "302" "$CODE" "$HDR_HEAD"

HDR_BOT="$TMP_DIR/r_bot.hdr"
CODE=$(curl -sS -D "$HDR_BOT" -o /dev/null -w "%{http_code}" \
  -A "Slackbot-LinkExpanding 1.0" \
  "$BASE_URL/r/$SLUG")
check_status "GET /r/$SLUG (bot UA filtered)" "302" "$CODE" "$HDR_BOT"

HDR_REAL="$TMP_DIR/r_real.hdr"
CODE=$(curl -sS -D "$HDR_REAL" -o /dev/null -w "%{http_code}" \
  -A "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1" \
  "$BASE_URL/r/$SLUG")
check_status "GET /r/$SLUG (mobile scan)" "302" "$CODE" "$HDR_REAL"
grep -qi "^location: https://" "$HDR_REAL" || fail "GET /r/$SLUG missing Location header"
pass "Redirect Location header verified"

echo "------------------------------------------------------------"
echo "ALL SMOKE CHECKS PASSED"
