"""Collect missing review text from existing out_*_retail_com.csv files.

Collection never writes to the database. Reuse the same output to resume.
The separate apply command only fills still-empty fields in the selected batches.
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

# A recovery bundle can also run under fpkt_api/test_output/<run>/ on the host.
HERE = Path(__file__).resolve().parent
SOURCE_DIR = HERE / "test_output"
if HERE.parent.name == "test_output" and HERE.parent.parent.name == "fpkt_api":
    SOURCE_DIR = HERE.parent
    sys.path.insert(1, str(HERE.parent.parent))

from ops_test import (
    fallback_review_url, format_detailed_review_content, review_content_count,
    review_for_product, to_int, url_pid,
)
from phase_probe import default_api_dir
from similar_backfill import ACCOUNT_NAME, COUNTRY, connect_db, is_flipkart_url, table_for_product


CONTENT = "detailed_review_content"
FIELDS = ("product", "batch_id", "item", "product_url", "review_count", CONTENT)


def key(row):
    product, batch, item = row["product"], row["batch_id"], row["item"]
    table_for_product(product)
    if not re.fullmatch(r"f_\d{8}_\d{6}", batch):
        raise ValueError(f"Invalid batch {batch!r}")
    url = row["product_url"]
    if not is_flipkart_url(url) or not item or url_pid(url) != item:
        raise ValueError(f"Invalid product URL for {item!r}")
    return product.upper(), batch, item


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        yield from csv.DictReader(stream)


def targets(paths):
    result = {}
    for path in paths:
        for row in read_csv(path):
            if row["country"] != COUNTRY or row["account_name"] != ACCOUNT_NAME:
                continue
            if row[CONTENT].strip() or not (to_int(row["count_of_reviews"]) or 0):
                continue
            result[key(row)] = row
    return result


def collect_one(api_dir, row):
    url = fallback_review_url(row["product_url"])
    expected = min(20, to_int(row["count_of_reviews"]))
    reviews = review_for_product(api_dir, url, 1 if expected <= 10 else 2, 20)
    unique = [r for r in reviews if not r["duplicate"]]
    if len(unique) < expected:
        more = review_for_product(api_dir, url, 5, 50)
        expanded = [r for r in more if not r["duplicate"]]
        if len(expanded) > len(unique):
            unique = expanded
    text = format_detailed_review_content(unique)
    if not text:
        raise ValueError("No review text")
    return {**row, CONTENT: text, "review_count": min(20, len(unique))}


def completed(path):
    result = {}
    for row in read_csv(path):
        k = key(row)
        count = int(row["review_count"])
        if (k in result or not 1 <= count <= 20 or review_content_count(row[CONTENT]) != count
                or not row[CONTENT].startswith("review1 - ") or "\x00" in row[CONTENT]):
            raise ValueError(f"Invalid or duplicate result for {k}")
        result[k] = row
    return result


def collect(args):
    wanted = targets(args.inputs)
    done = completed(args.output) if args.output.exists() else {}
    if done.keys() - wanted.keys():
        raise ValueError("Output includes rows outside the input batches")
    pending = [row for k, row in wanted.items() if k not in done]
    print(f"eligible={len(wanted)} resumed={len(done)} pending={len(pending)}", flush=True)
    if not pending:
        return 0
    if not (args.api_dir / "review_curl.txt").is_file():
        raise FileNotFoundError("Missing review_curl.txt")

    def fetch(row):
        try:
            return collect_one(args.api_dir, row)
        except Exception as exc:
            print(f"failed item={row['item']} error={type(exc).__name__}", flush=True)
            return None

    recovered = 0
    with args.output.open("a", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction="ignore")
        if stream.tell() == 0:
            writer.writeheader()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for i, result in enumerate(pool.map(fetch, pending), 1):
                if result:
                    writer.writerow(result)
                    stream.flush()
                    recovered += 1
                if i % 25 == 0 or i == len(pending):
                    print(f"processed={i}/{len(pending)} recovered={recovered}", flush=True)
    return int(recovered != len(pending))


def apply_rows(conn, rows):
    """One transaction. Never overwrite text added since the export."""
    updated = 0
    with conn, conn.cursor() as cursor:
        for (product, batch, item), row in rows.items():
            table = table_for_product(product)
            cursor.execute(
                f"""UPDATE {table}
                       SET detailed_review_content = %s
                     WHERE batch_id = %s AND account_name = %s
                       AND country = %s AND product = %s AND item = %s
                       AND product_url = %s
                       AND NULLIF(BTRIM(detailed_review_content), '') IS NULL""",
                (row[CONTENT], batch, ACCOUNT_NAME, COUNTRY, product, item, row["product_url"]),
            )
            if cursor.rowcount not in (0, 1):
                raise RuntimeError(f"Ambiguous update for {product} {batch} {item}")
            updated += cursor.rowcount
    return updated


def apply_file(path, source_dir, expected_rows=None):
    rows = completed(path)
    batches = sorted({(product.lower(), batch) for product, batch, _ in rows})
    paths = [source_dir / f"ops_{product}_{batch[2:]}" / f"out_{product}_retail_com.csv"
             for product, batch in batches]
    wanted = targets(paths)
    expected = len(wanted) if expected_rows is None else expected_rows
    if not rows or len(rows) != expected or not rows.keys() <= wanted.keys() or any(
        row["product_url"] != wanted[k]["product_url"] for k, row in rows.items()
    ):
        raise ValueError("Review file does not match expected count or eligible source rows")
    print(f"Verified {len(rows)} rows for {batches}", flush=True)
    with closing(connect_db()) as conn:
        updated = apply_rows(conn, rows)
    print(f"Committed: updated={updated} skipped_existing_or_changed={len(rows)-updated}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("collect")
    run.add_argument("inputs", type=Path, nargs="+")
    run.add_argument("--api-dir", type=Path, default=default_api_dir())
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--workers", type=int, choices=range(1, 7), default=3)
    apply = commands.add_parser("apply", help="Update only missing review text in the original batches")
    apply.add_argument("--file", type=Path, default=HERE / "reviews.csv")
    apply.add_argument("--source-dir", type=Path, default=SOURCE_DIR)
    apply.add_argument("--expected-rows", type=int, help="Explicit number of recovered rows if some reviews have no text")
    args = parser.parse_args()
    if args.command == "apply":
        apply_file(args.file, args.source_dir, args.expected_rows)
        return 0
    return collect(args)


if __name__ == "__main__":
    raise SystemExit(main())
