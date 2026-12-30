"""Keep Flipkart popularity from the selected listing, then the same product in BSR."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlsplit


def sku_popularity_from_url(url: Any) -> str | None:
    url = str(url or "")
    labels = []
    if "spotlightTagId=default_BestsellerId" in url:
        labels.append("Bestseller")
    if "spotlightTagId=default_TrendingId" in url:
        labels.append("Trending")
    return ", ".join(labels) if labels else None


def _listing_pid(row: dict) -> str | None:
    try:
        url = urlsplit(str(row.get("product_url") or ""))
        if url.scheme not in {"http", "https"} or url.hostname not in {"flipkart.com", "www.flipkart.com"}:
            return None
        values = parse_qs(url.query, keep_blank_values=True).get("pid", [])
    except ValueError:
        return None
    if len(values) != 1 or not re.fullmatch(r"[A-Z0-9]+", values[0]):
        return None
    pid = values[0]
    for field in ("product_id", "_source_product_id", "fsn", "item"):
        value = str(row.get(field) or "").strip()
        if value and value != pid:
            return None
    return pid


def _popularity(row: dict) -> str | None:
    value = row.get("sku_popularity")
    if value is not None and str(value).strip():
        return value
    return sku_popularity_from_url(row.get("product_url"))


def listing_popularity(primary: dict, bsr: dict | None) -> str | None:
    value = _popularity(primary)
    if value or not bsr or primary is bsr:
        return value
    pid = _listing_pid(primary)
    if pid and pid == _listing_pid(bsr):
        return _popularity(bsr)
    return None
