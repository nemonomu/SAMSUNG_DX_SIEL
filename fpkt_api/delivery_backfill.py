"""Recover current Flipkart TV delivery values for blank rows of one existing batch.

collect reads the DB and checkpoints successful lookups with their actual check time.
apply reads that CSV, never calls Flipkart, and updates only matching blank rows.
The lookup is a new observation, not a reconstruction of a past delivery estimate.
"""

import argparse
import csv
import re
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ops_test import delivery_availability_value, detail_api_response, target_detail_response
from phase_probe import default_api_dir
from fpkt_merge import url_item
from similar_backfill import connect_db, is_flipkart_url


TABLE = "dx_siel.dx_siel_tv_retail_com"
SCOPE = """batch_id = %s AND account_name = 'Flipkart'
           AND country = 'SIEL' AND product = 'TV'"""
FIELDS = ("batch_id", "id", "item", "product_url", "crawl_datetime",
          "checked_at", "delivery_availability")
IST = timezone(timedelta(hours=5, minutes=30))


def snapshot(cursor, batch):
    cursor.execute(f"""SELECT id, item, product_url, crawl_datetime, delivery_availability
                       FROM {TABLE} WHERE {SCOPE} ORDER BY id""", (batch,))
    rows = {str(row_id): (item, url, stamp, value)
            for row_id, item, url, stamp, value in cursor.fetchall()}
    if not rows:
        raise ValueError(f"No Flipkart TV rows in {batch}")
    return rows


def missing(rows):
    return {key for key, row in rows.items() if not (row[3] or "").strip()}


def read_results(path, batch, rows):
    results = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames != list(FIELDS):
            raise ValueError("Unexpected delivery CSV header")
        for row in reader:
            key = row["id"]
            if row["batch_id"] != batch or key not in rows or key in results:
                raise ValueError(f"Unexpected or duplicate row {key}")
            item, url, stamp, _ = rows[key]
            value = (row["delivery_availability"] or "").strip()
            if (not item or not is_flipkart_url(url) or url_item(url) != item
                    or row["item"] != item or row["product_url"] != url
                    or not stamp or datetime.fromisoformat(row["crawl_datetime"]) != stamp
                    or datetime.fromisoformat(row["checked_at"]).tzinfo is None
                    or not re.match(r"^(?:Delivery by .+|Not deliverable\b|Delivery (?:is )?(?:not available|unavailable)\b)", value, re.I)
                    or re.search(r"\b(?:installation|demo)\b", value, re.I)):
                raise ValueError(f"Invalid delivery CSV row {key}")
            results[key] = value
    return results


def collect(batch, path, api_dir):
    with closing(connect_db()) as conn, conn.cursor() as cur:
        rows = snapshot(cur, batch)
    done = read_results(path, batch, rows) if path.exists() else {}
    blanks = missing(rows)
    pending = sorted(blanks - done.keys(), key=int)
    print(f"batch={batch} total={len(rows)} blank={len(blanks)} pending={len(pending)}")
    if not pending:
        return
    if not (api_dir / "detail_curl.txt").is_file():
        raise FileNotFoundError(api_dir / "detail_curl.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    recovered = 0
    with path.open("a", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        if stream.tell() == 0:
            writer.writerow(FIELDS)
        for i, key in enumerate(pending, 1):
            item, url, stamp, _ = rows[key]
            if not item or not stamp or not is_flipkart_url(url) or url_item(url) != item:
                print(f"skip id={key} invalid URL, item or crawl time")
                continue
            if i > 1:
                time.sleep(1)
            try:
                raw = detail_api_response(api_dir, url)
                verified = target_detail_response(raw, item, "tv")
                value = delivery_availability_value(verified, "tv")
            except Exception as exc:
                print(f"failed id={key} item={item} error={type(exc).__name__}")
                if getattr(exc, "code", None) in (401, 403, 429):
                    raise SystemExit(f"Stopped on HTTP {exc.code}. CSV retained for resume.")
                continue
            if value:
                writer.writerow([batch, key, item, url, stamp.isoformat(),
                                 datetime.now(IST).isoformat(), value])
                stream.flush()
                recovered += 1
            print(f"[{i}/{len(pending)}] {item} {value or 'UNCONFIRMED'}")
    print(f"new={recovered} unresolved={len(pending)-recovered} csv={path} DB unchanged")


def apply(batch, path):
    with closing(connect_db()) as conn, conn, conn.cursor() as cur:
        before = snapshot(cur, batch)
        results = read_results(path, batch, before)
        if not results:
            raise ValueError("No successful lookups to apply")
        targets = missing(before) & results.keys()
        for key in sorted(targets, key=int):
            item, url, stamp, _ = before[key]
            cur.execute(f"""UPDATE {TABLE} SET delivery_availability = %s
                            WHERE {SCOPE} AND id = %s AND item = %s
                              AND product_url = %s AND crawl_datetime = %s
                              AND NULLIF(BTRIM(delivery_availability), '') IS NULL""",
                        (results[key], batch, int(key), item, url, stamp))
            if cur.rowcount != 1:
                raise RuntimeError(f"Row {key} changed during update; rolling back")
        after = snapshot(cur, batch)
        expected = dict(before)
        for key in targets:
            expected[key] = (*before[key][:3], results[key])
        if after != expected:
            raise RuntimeError("Batch verification failed; rolling back")
    print(f"COMMITTED batch={batch} total={len(after)} updated={len(targets)} "
          f"filled={len(after)-len(missing(after))} remaining={len(missing(after))}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("collect", "apply"))
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--api-dir", type=Path, default=default_api_dir())
    parser.add_argument("--file", type=Path, help="Defaults to ~/siel_logs/delivery/<batch_id>.csv")
    args = parser.parse_args()
    batch = args.batch_id
    if not re.fullmatch(r"f_[0-9]{8}_[0-9]{6}", batch):
        parser.error("Expected f_YYYYMMDD_HHMMSS")
    path = args.file or Path.home() / "siel_logs" / "delivery" / f"{batch}.csv"
    if args.command == "collect":
        collect(batch, path, args.api_dir)
    else:
        apply(batch, path)


if __name__ == "__main__":
    main()
