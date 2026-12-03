"""Bind observed Amazon.in rating presence to the normal retail batch output."""

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit


def asin_for_url(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc not in {"amazon.in", "www.amazon.in"}:
        return None
    match = re.search(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)", parsed.path)
    return match[1] if match else None


def rating_observation(source_url, asin, snapshot):
    if (not isinstance(snapshot, dict) or not asin or asin_for_url(source_url) != asin
            or asin_for_url(snapshot.get("url")) != asin or set(snapshot.get("asins", [])) != {asin}):
        return None
    labels = {label.strip() for label in snapshot.get("labels", []) if isinstance(label, str)}
    if len(labels) != 1:
        return None
    (label,) = labels
    match = re.fullmatch(r"([0-5](?:\.[0-9])?) out of 5 stars", label)
    if match and 0 < float(match[1]) <= 5:
        return {"field": "star_rating", "item": asin, "value": match[1], "quote": label,
                "stage": "captured_field", "comparison": "presence",
                "observed_at": datetime.now(timezone.utc).isoformat()}
    return None


def publish_committed_batch(path, receipt, digest, root, importer):
    """Use the importer's own merge and require its full successful commit receipt."""
    full_count = receipt.get("rows_full")
    listing_count = receipt.get("rows_listing")
    if (receipt.get("returncode") != 0 or type(full_count) is not int or full_count <= 0
            or type(listing_count) is not int or receipt.get("inserted_total") != full_count + listing_count):
        return
    payload = Path(path).read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        return
    listing, detail, skipped = {}, {}, set()
    for line in payload.splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        stage = rec.get("stage")
        if stage not in {"main", "bsr", "detail"}:
            continue
        if (rec.get("account_name") or "").casefold() != "amazon":
            return
        key = importer.listing_key(rec)
        if not key:
            continue
        if stage in {"main", "bsr"}:
            listing.setdefault(key, {}).setdefault(stage, rec)
        else:
            skip = rec.get("_detail_skip")
            if skip and not (skip == "asin_mismatch" and rec.get("redirect") is True):
                skipped.add(key)
            else:
                detail[key] = rec
    rows = importer.merge(listing, detail, max_n=999999, exclude_keys=skipped, renumber_ranks=True)
    if len(rows) != full_count or min(len(listing), 999999) != listing_count:
        return
    duplicates = Counter((row["product"], row["batch_id"], row["item"], row["product_url"]) for row in rows)
    groups = defaultdict(list)
    for row in rows:
        product, batch, item, url = (row[key] for key in ("product", "batch_id", "item", "product_url"))
        if (product not in {"TV", "REF", "LDY"} or not isinstance(batch, str)
                or not re.fullmatch(r"a_[0-9]{8}_[0-9]{6}", batch)):
            continue
        day = datetime.fromisoformat(row["crawl_datetime"]).date().isoformat()
        records = groups[product, batch, day]
        record = detail.get(item) or {}
        observation = record.get("_column_rating_observation")
        if (observation and not row.get("redirect") and record.get("batch_id") == batch
                and observation.get("item") == item and asin_for_url(url) == item
                and duplicates[product, batch, item, url] == 1):
            records.append(dict(observation, product_url=url))
    for (product, batch, day), records in groups.items():
        folder = Path(root) / "SIEL" / product / "amazon" / day
        folder.mkdir(parents=True, exist_ok=True)
        document = {"country": "SIEL", "product": product, "retailer": "Amazon",
                    "data_date": day, "batch_id": batch, "observations": records}
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=folder, delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(document, stream, ensure_ascii=False)
            temporary.replace(folder / f"{batch}.json")
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
