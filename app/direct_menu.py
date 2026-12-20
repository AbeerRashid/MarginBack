"""
MarginBack — zero-cost direct restaurant menu extractor (app/direct_menu.py)

Waterfall:
  1. Fetch HTML with httpx + compute SHA-256 content_hash.
  2. Parse Schema.org JSON-LD (MenuItem / Offer) including @graph & nested dicts.
  3. Fallback to splitting price-bearing text lines into (name, price) pairs.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from bs4 import BeautifulSoup
import httpx

PRICE_RE = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{2})?)")
SPLIT_PRICE_RE = re.compile(
    r"^(?P<name>.+?)\s*(?:[-–—:|•·]|\s{2,})?\s*\$\s?(?P<price>\d{1,3}(?:,\d{3})*(?:\.\d{2})?)$"
)


def _normalize_price_str(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return f"{float(raw):.2f}"
    match = PRICE_RE.search(str(raw).replace(",", ""))
    if match:
        return match.group(1).replace(",", "")
    plain = re.search(r"\b(\d+(?:\.\d{1,2})?)\b", str(raw).strip())
    return plain.group(1) if plain else None


def _walk_menu_nodes(node: Any, out: list[dict[str, str]]) -> None:
    if isinstance(node, dict):
        raw_type = node.get("@type")
        if isinstance(raw_type, list):
            types = [str(t).lower() for t in raw_type]
        elif raw_type:
            types = [str(raw_type).lower()]
        else:
            types = []

        if "menuitem" in types or "offer" in types:
            name = node.get("name")
            offers = node.get("offers")
            price_raw = None
            if isinstance(offers, dict):
                price_raw = offers.get("price") or offers.get("lowPrice")
            elif isinstance(offers, list) and offers and isinstance(offers[0], dict):
                price_raw = offers[0].get("price") or offers[0].get("lowPrice")
            if price_raw is None:
                price_raw = node.get("price")

            price_str = _normalize_price_str(price_raw)
            if name and price_str is not None:
                out.append({"name": str(name).strip(), "price": price_str})

        for value in node.values():
            _walk_menu_nodes(value, out)
    elif isinstance(node, list):
        for item in node:
            _walk_menu_nodes(item, out)


def _extract_html_fallback(soup: BeautifulSoup, limit: int = 200) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen_lines: set[str] = set()

    for line in soup.get_text("\n").splitlines():
        cleaned = re.sub(r"\s+", " ", line).strip()
        if len(cleaned) < 4 or len(cleaned) > 140 or cleaned in seen_lines:
            continue
        if not PRICE_RE.search(cleaned):
            continue
        seen_lines.add(cleaned)

        match = SPLIT_PRICE_RE.match(cleaned)
        if match:
            name = match.group("name").strip(" -–—:|•·")
            price = match.group("price").replace(",", "")
            if len(name) >= 2:
                items.append({"name": name, "price": price})
                if len(items) >= limit:
                    break

    return items


def fetch_direct_menu(url: str, timeout: float = 15.0) -> dict[str, Any]:
    headers = {
        "User-Agent": "MarginBackAudit/0.1 (+https://marginback.ca)",
        "Accept": "text/html,application/xhtml+xml",
    }
    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
        resp = client.get(url)
        resp.raise_for_status()

    html = resp.text
    content_hash = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
    soup = BeautifulSoup(html, "html.parser")

    json_ld_items: list[dict[str, str]] = []
    for tag in soup.find_all("script", type="application/ld+json"):
        raw = tag.string or tag.get_text() or ""
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        _walk_menu_nodes(parsed, json_ld_items)

    if json_ld_items:
        method = "json_ld"
        items = json_ld_items[:200]
    else:
        method = "html_fallback"
        items = _extract_html_fallback(soup, limit=200)

    return {
        "source_url": str(resp.url),
        "content_hash": content_hash,
        "method": method,
        "items": items,
    }
