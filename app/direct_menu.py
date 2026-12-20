"""
MarginBack — zero-cost direct website menu extractor (app/direct_menu.py)

Fetches a restaurant's direct website or ordering page with httpx and
extracts menu items/prices from Schema.org JSON-LD first, falling back to
lightweight BeautifulSoup HTML parsing. Computes a SHA-256 content hash for
idempotent sync caching.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import httpx
from bs4 import BeautifulSoup

_PRICE_RE = re.compile(r"(?:CA\$|CAD|\$)\s*(\d+(?:\.\d{1,2})?)")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-CA,en;q=0.9",
}


def _parse_price_num(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return round(val, 2) if val > 0 else None
    match = _PRICE_RE.search(str(raw))
    if not match:
        return None
    try:
        val = float(match.group(1))
    except ValueError:
        return None
    return round(val, 2) if val > 0 else None


def _extract_json_ld_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    def walk(node: Any, section_name: str | None = None) -> None:
        if isinstance(node, list):
            for child in node:
                walk(child, section_name)
            return
        if not isinstance(node, dict):
            return

        node_type = node.get("@type")
        types = (
            {str(t).lower() for t in node_type}
            if isinstance(node_type, list)
            else {str(node_type or "").lower()}
        )

        current_section = section_name
        if "menusection" in types and node.get("name"):
            current_section = str(node["name"]).strip()

        if "menuitem" in types:
            name = str(node.get("name") or "").strip()
            offers = node.get("offers")
            price = None
            if isinstance(offers, dict):
                price = _parse_price_num(offers.get("price"))
            elif isinstance(offers, list):
                for offer in offers:
                    if isinstance(offer, dict):
                        price = _parse_price_num(offer.get("price"))
                        if price is not None:
                            break
            if name and price is not None:
                key = name.lower()
                if key not in seen_names:
                    seen_names.add(key)
                    desc = node.get("description")
                    items.append(
                        {
                            "name": name,
                            "description": str(desc).strip() if desc else None,
                            "category": current_section or "Direct Menu",
                            "price": price,
                        }
                    )

        for key in ("@graph", "hasMenu", "hasMenuSection", "hasMenuItem", "itemListElement"):
            if key in node:
                walk(node[key], current_section)

    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_text = tag.string or tag.get_text() or ""
        if not raw_text.strip():
            continue
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            continue
        walk(payload)

    return items


def _extract_html_fallback_items(soup: BeautifulSoup) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for container in soup.find_all(["li", "article", "tr", "div"]):
        text = " ".join(container.get_text(" ", strip=True).split())
        if len(text) < 6 or len(text) > 260:
            continue
        match = _PRICE_RE.search(text)
        if not match:
            continue
        price = _parse_price_num(match.group(0))
        if price is None:
            continue

        prefix = text[: match.start()].strip(" -–—:|·")
        # Keep short dish-like labels and skip obvious nav/footer noise
        if not prefix or len(prefix) > 90:
            continue
        key = prefix.lower()
        if key in seen_names:
            continue
        seen_names.add(key)
        items.append(
            {
                "name": prefix,
                "description": None,
                "category": "Direct Menu",
                "price": price,
            }
        )
        if len(items) >= 150:
            break

    return items


def fetch_direct_menu(url: str, timeout_seconds: float = 15.0) -> dict[str, Any]:
    with httpx.Client(
        headers=DEFAULT_HEADERS,
        timeout=timeout_seconds,
        follow_redirects=True,
    ) as client:
        resp = client.get(url)
        resp.raise_for_status()
        html = resp.text
        final_url = str(resp.url)

    content_hash = hashlib.sha256(html.encode("utf-8", errors="ignore")).hexdigest()
    soup = BeautifulSoup(html, "html.parser")

    json_ld_items = _extract_json_ld_items(soup)
    if json_ld_items:
        method = "json_ld"
        items = json_ld_items
    else:
        method = "html_fallback"
        items = _extract_html_fallback_items(soup)

    return {
        "source_url": url,
        "final_url": final_url,
        "method": method,
        "content_hash": content_hash,
        "items": items,
    }
