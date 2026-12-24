from __future__ import annotations

import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fpkt_api"))
import ops_test as ops
import review_backfill as backfill
from phase_probe import review_rows_from_response


def atlas(*cards):
    return {"widget": {"type": "ATLAS_WIDGET", "widgetName": "ATLAS_ASPECT_REVIEWS",
                       "data": {"dlsData": {"gridData_0": {"value": [{"value": c} for c in cards]}}}}}


def card(index):
    return {
        "RatingStarsData_0": {"value": {"rating": 4}},
        "label_14": {"value": {"text": "Good"}},
        "label_16": {"value": {"text": "Test buyer"}},
        "label_19": {"value": {"text": "Verified Buyer"}},
        "label_20": {"value": {"text": "1 year ago"}},
        "customEllipsisData_0": {"value": {"prependingText": f"Full review\n{index}", "seeMoreText": "more"}},
        "likeDislikeData_0": {"value": {"reviewId": str(index), "upvoteCount": 0}},
        "gridData_1": {"value": [{"value": {"label_5": {"value": {"text": "65"}}}}]},
    }


def response(*slots):
    return {"RESPONSE": {"slots": list(slots)}}


class ReviewTests(unittest.TestCase):
    def test_legacy_and_atlas_in_order_skip_nonreviews(self):
        old = {"widget": {"type": "REVIEWS", "data": {"renderableComponents": [
            {"value": {"id": "old", "text": "brief", "rating": 5, "fullText": "full review"}}]}}}
        empty = {**card(2), "customEllipsisData_0": {"value": {"prependingText": "  "}}}
        rows = review_rows_from_response(response(old, atlas(None, empty, {}, card(1))))
        self.assertEqual([r["text"] for r in rows], ["full review", "Full review\n1"])
        self.assertEqual(rows[1], {"id": "1", "text": "Full review\n1", "rating": 4,
                                   "title": "Good", "author": "Test buyer", "created": "1 year ago",
                                   "helpful_count": 0, "certified_buyer": True})

    def test_two_pages_no_retry_and_output_format(self):
        pages = [response(atlas(*(card(i) for i in range(start, start + 10)))) for start in (0, 10)]
        with patch.object(ops, "page_fetch_curl_commands", return_value=[(0, "url", "{}", {})]), \
                patch.object(ops, "fetch_json", side_effect=pages) as fetch:
            rows, log = ops.review_for_product_with_retries(
                Path("."), "https://www.flipkart.com/x/product-reviews/y?pid=A", 2, 5, 20, 67, 2, "A")
        self.assertEqual(log, [])
        self.assertEqual([c.args[2]["pageContext"]["pageNumber"] for c in fetch.call_args_list], [1, 2])
        self.assertEqual(len({r["id"] for r in rows}), 20)
        self.assertEqual(ops.review_content_count(ops.format_detailed_review_content(rows)), 20)

    def test_overlapping_pages_expand_until_twenty_distinct_ids(self):
        pages = {1: range(10), 2: range(9, 19), 3: range(19, 20)}

        def fetch(url, headers, body):
            return response(atlas(*(card(i) for i in pages[body["pageContext"]["pageNumber"]])))

        with patch.object(ops, "page_fetch_curl_commands", return_value=[(0, "url", "{}", {})]), \
                patch.object(ops, "fetch_json", side_effect=fetch):
            rows, log = ops.review_for_product_with_retries(
                Path("."), "https://www.flipkart.com/x/product-reviews/y?pid=A", 2, 5, 20, 67, 2, "A")
        self.assertEqual([r["id"] for r in rows], [str(i) for i in range(20)])
        self.assertEqual(rows[-1]["page"], 3)
        self.assertTrue(log)
        self.assertEqual(ops.format_detailed_review_content([
            {"id":"1", "text":"Good"}, {"id":"1", "text":"Good", "duplicate": True},
            {"id":"2", "text":"Good"}]), "review1 - Good ||| review2 - Good")

    def test_fallback_legacy(self):
        rows = review_rows_from_response({"x": {"rating": 3, "reviewText": "ok", "author": "A"}})
        self.assertEqual(rows[0]["text"], "ok")


class BackfillTests(unittest.TestCase):
    def setUp(self):
        self.row = dict(country="SIEL", product="TV", batch_id="f_20261222_011521", item="TEST",
                        product_url="https://www.flipkart.com/model/p/a?pid=TEST", account_name="Flipkart",
                        count_of_reviews="30", detailed_review_content="")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.source = self.folder / "ops_tv_20261222_011521" / "out_tv_retail_com.csv"
        self.source.parent.mkdir()
        self.out = self.folder / "reviews.csv"

    def write(self, path, rows):
        with path.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    def test_only_missing_and_matching_product(self):
        for change in ({"detailed_review_content": "exists"}, {"count_of_reviews": "0"},
                       {"account_name": "other"}, {"country": "other"}):
            self.write(self.source, [{**self.row, **change}])
            self.assertEqual(backfill.targets([self.source]), {})
        self.write(self.source, [{**self.row, "item": "OTHER"}])
        with self.assertRaises(ValueError):
            backfill.targets([self.source])

    def test_apply_checks_export_and_only_updates_empty_content(self):
        self.write(self.source, [self.row])
        result = {**self.row, "detailed_review_content": "review1 - buyer's text", "review_count": 1}
        self.write(self.out, [result])
        with patch.object(backfill, "connect_db") as connect:
            cursor = connect.return_value.cursor.return_value.__enter__.return_value
            cursor.rowcount = 1
            backfill.apply_file(self.out, self.folder)
            query, args = cursor.execute.call_args.args
            self.assertEqual(query.split("SET")[1].split("WHERE")[0].strip(), "detailed_review_content = %s")
            self.assertIn("NULLIF(BTRIM(detailed_review_content), '') IS NULL", query)
            self.assertEqual(args, (result[backfill.CONTENT], self.row["batch_id"], "Flipkart", "SIEL",
                                    "TV", "TEST", self.row["product_url"]))
            self.write(self.out, [{**result, "product_url": self.row["product_url"] + "&other=1"}])
            with self.assertRaises(ValueError):
                backfill.apply_file(self.out, self.folder)
            connect.assert_called_once()

    def test_ambiguous_update_aborts_transaction(self):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value.rowcount = 2
        with self.assertRaises(RuntimeError):
            backfill.apply_rows(conn, {backfill.key(self.row): self.row})
        self.assertIs(conn.__exit__.call_args.args[0], RuntimeError)
