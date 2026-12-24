"""Choose Flipkart listing fields without copying values between products."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit


def url_item(url: str) -> str | None:
    try:
        parsed = urlsplit(str(url))
        if parsed.scheme.lower() not in ('http', 'https') or (parsed.hostname or '').lower() not in ('flipkart.com', 'www.flipkart.com'):
            return None
        values = parse_qs(parsed.query, keep_blank_values=True).get('pid', [])
    except ValueError:
        return None
    if len(values) != 1 or not re.fullmatch(r'[A-Z0-9]+', values[0]):
        return None
    return values[0]


def listing_pid(row: dict) -> str | None:
    """Return a single valid URL pid only when explicit product IDs agree."""
    pid = url_item(row.get('product_url') or '')
    if not pid:
        return None
    # JSONL fsn/item are generated from the URL; they are not independent proof.
    fields = ('product_id', '_source_product_id', 'fsn', 'item')
    if '_source_product_id' in row and not present(row.get('_source_product_id')):
        return None
    if not any(present(row.get(field)) for field in fields):
        return None
    for field in fields:
        value = row.get(field)
        if value is not None and str(value).strip() and str(value).strip() != pid:
            return None
    return pid


def verified_detail(row: dict) -> bool:
    verified = row.get('_identity_verified_pid')
    url = row.get('source_url') or row.get('product_url') or row.get('review_url') or ''
    if not verified or url_item(url) != verified:
        return False
    return all(not present(row.get(field)) or str(row[field]).strip() == verified
               for field in ('product_id', 'fsn', 'item'))


def present(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def listing_lid(row: dict) -> str | None:
    try:
        values = parse_qs(urlsplit(str(row.get('product_url') or '')).query,
                          keep_blank_values=True).get('lid', [])
    except ValueError:
        return None
    if len(values) != 1 or not present(values[0]):
        return None
    lid = values[0]
    for field in ('listing_id', '_source_listing_id'):
        value = row.get(field)
        if present(value) and str(value).strip() != lid:
            return None
    return lid


def listing_value(main: dict | None, bsr: dict | None, field: str):
    """Return (value, source); only copy BSR to MAIN with verified identities."""
    main = main or {}
    bsr = bsr or {}
    if main and present(main.get(field)):
        return main[field], 'main'
    if not bsr or not present(bsr.get(field)):
        return None, 'empty'
    if not main:
        return bsr[field], 'bsr_only'
    main_pid, bsr_pid = listing_pid(main), listing_pid(bsr)
    if not main_pid or not bsr_pid or main_pid != bsr_pid:
        return None, 'identity_blocked'
    return bsr[field], 'bsr_fallback'
