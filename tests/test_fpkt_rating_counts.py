from __future__ import annotations

import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "fpkt_api"))

import siel_log  # noqa: E402
from main_probe import extract_products  # noqa: E402
from ops_test import build_schema_outputs, detail_from_api_response, publish_sponsorship_evidence  # noqa: E402


def test_column_evidence_preserves_only_the_selected_listing_card():
    def card(item, sponsored, stage):
        url = f"https://www.flipkart.com/product/p/example?pid={item}"
        value = {"id": item, "baseUrl": url, "isSponsored": sponsored}
        response = {"RESPONSE": {"slots": [{"widget": {"type": "PRODUCT_SUMMARY",
                    "data": {"products": [{"productInfo": {"value": value}}]}}}]}}
        row, = extract_products(response, page=2, capture_sponsorship=True)
        return {**row, "stage": stage, "listing_page": 2, "page_position": 1,
                "sponsorship_observed_at": "2026-06-02T12:00:00+05:30"}

    main = [card("SIM1", False, "main"), card("SIM2", True, "main")]
    bsr = [card("SIM1", True, "bsr")]
    batch = "f_20260602_120000"
    for product in ("TV", "REF", "LDY"):
        rows, _, _ = build_schema_outputs(product, main, bsr, [], [], "2026-06-02T12:00:00", batch)
        assert rows[0]["sku_status"] is None
        rows[1]["sku_status"] = None  # A downstream omission leaves the captured marker intact.
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"DX_COLUMN_EVIDENCE_DIR": folder}):
            publish_sponsorship_evidence(product, batch, main, bsr, rows)
            path = Path(folder) / "SIEL" / product / "flipkart" / "2026-06-02" / f"{batch}.json"
            before = path.read_bytes()
            doc = json.loads(before)
            assert doc["batch_id"] == batch
            observation, = doc["observations"]
            assert (observation["item"], observation["value"], observation["product_url"]) == (
                "SIM2", "Sponsored", rows[1]["product_url"])
            assert '"isSponsored": true' in observation["quote"]
            publish_sponsorship_evidence(product, batch, main, bsr, rows)
            assert path.read_bytes() == before


def test_flipkart_popularity_falls_back_to_the_same_product_in_bsr():
    url = "https://www.flipkart.com/sample/p/itm?pid=TEST123"
    batch = "f_20261230_014013"
    at = "2026-12-30 01:40:33"
    main = {"product_url": url, "product_id": "TEST123", "main_rank": 3}
    bsr = {"product_url": url, "product_id": "TEST123", "bsr_rank": 1, "sku_popularity": "Trending"}
    writer = load_insert_module()

    for main_value, expected in ((None, "Trending"), (" ", "Trending"), ("Bestseller", "Bestseller")):
        retail, listing, source = build_schema_outputs(
            "ref", [{**main, "sku_popularity": main_value}], [bsr], [], [], at, batch
        )
        joined = {"TEST123": {row["stage"]: row for row in source}}
        assert retail[0]["sku_popularity"] == listing[0]["sku_popularity"] == expected
        assert writer.merge(joined, {}, max_n=0)[0]["sku_popularity"] == expected
        assert writer.merge(joined, {}, max_n=0, listing_only=True)[0]["sku_popularity"] == expected
        assert retail[0]["main_rank"] == 3
        assert retail[0]["bsr_rank"] == 1

    inconsistent_bsr = {**bsr, "product_id": "OTHER"}
    retail, _, _ = build_schema_outputs("ref", [main], [inconsistent_bsr], [], [], at, batch)
    assert retail[0]["sku_popularity"] is None


def load_insert_module():
    """DB/config 실제 모듈을 열지 않고 merge 로직만 불러온다."""
    psycopg2 = types.ModuleType("psycopg2")
    psycopg2_extras = types.ModuleType("psycopg2.extras")
    psycopg2.extras = psycopg2_extras
    stubs = {
        "psycopg2": psycopg2,
        "psycopg2.extras": psycopg2_extras,
        "config": types.ModuleType("config"),
        "siel_item_mst": types.ModuleType("siel_item_mst"),
    }
    previous = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        import insert_test_retail_com
        return insert_test_retail_com
    finally:
        for name, module in previous.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


insert_module = load_insert_module()


class FlipkartRatingCountTests(unittest.TestCase):
    def test_abbreviated_counts_are_rejected(self):
        for raw in ("31K Ratings", "10K", "1.1L ratings", "2 Cr ratings"):
            with self.subTest(raw=raw):
                self.assertTrue(siel_log.has_abbreviated_count(raw))
                self.assertIsNone(siel_log.parse_exact_count_int(raw))

    def test_exact_counts_are_accepted_and_westernized(self):
        self.assertEqual(siel_log.parse_exact_count_int("31,912 Ratings"), 31912)
        self.assertEqual(siel_log.parse_exact_count_int("1,10,239"), 110239)
        self.assertEqual(siel_log.best_exact_count_text("31", "31,912"), "31,912")

    def test_known_truncation_cases_choose_the_listing_count(self):
        cases = (
            ("31", "31,894", "31,894"),
            ("10", "10,941", "10,941"),
            ("1", "1,334", "1,334"),
            ("1", "110,239", "110,239"),
            ("55", "55,981", "55,981"),
        )
        for detail_count, listing_count, expected in cases:
            with self.subTest(detail=detail_count, listing=listing_count):
                self.assertEqual(
                    siel_log.best_exact_count_text(detail_count, listing_count),
                    expected,
                )

    def test_detail_parser_does_not_turn_31k_into_31(self):
        response = {"value": {"rating": 4.2, "reviewText": "31K Ratings & 3,359 Reviews"}}
        detail = detail_from_api_response(
            response,
            "https://www.flipkart.com/sample/p/itm?pid=TEST123",
            "tv",
        )

        self.assertIsNone(detail["count_of_star_ratings"])
        self.assertEqual(detail["count_of_reviews"], 3359)
        self.assertTrue(detail["_rating_count_abbreviated"])

    def test_abbreviated_target_does_not_take_similar_product_count(self):
        response = {
            "target": {"rating": 4.2, "reviewText": "31K Ratings & 3,359 Reviews"},
            "similar_product": {"value": "1,234 Ratings"},
        }
        detail = detail_from_api_response(
            response,
            "https://www.flipkart.com/sample/p/itm?pid=TEST123",
            "tv",
        )

        self.assertIsNone(detail["count_of_star_ratings"])
        self.assertEqual(detail["count_of_reviews"], 3359)
        self.assertTrue(detail["_rating_count_abbreviated"])

    def test_detail_parser_keeps_exact_count(self):
        response = {"value": {"rating": 4.2, "reviewText": "31,912 Ratings & 3,359 Reviews"}}
        detail = detail_from_api_response(
            response,
            "https://www.flipkart.com/sample/p/itm?pid=TEST123",
            "tv",
        )

        self.assertEqual(detail["count_of_star_ratings"], 31912)
        self.assertEqual(detail["count_of_reviews"], 3359)
        self.assertFalse(detail["_rating_count_abbreviated"])

    def test_output_and_db_merge_use_the_same_safe_value(self):
        url = "https://www.flipkart.com/sample/p/itm?pid=TEST123"
        main = {
            "product_url": url,
            "product_id": "TEST123",
            "product_name": "Sample",
            "star_rating": "4.2",
            "count_of_star_ratings": "31,912",
            "count_of_reviews": "3,359",
            "crawl_datetime": "2026-08-27 12:00:00",
        }
        detail = {
            "source_url": url,
            "fsn": "TEST123",
            "star_rating": "4.2",
            "count_of_star_ratings": "31",
            "crawl_datetime": "2026-08-27 12:01:00",
        }

        retail_rows, product_rows, _jsonl_rows = build_schema_outputs(
            "tv", [main], [], [detail], [], "2026-08-27 12:00:00", "f_20260827_120000"
        )
        listing = {
            "TEST123": {
                "main": {
                    **main,
                    "account_name": "flipkart",
                    "product": "tv",
                    "batch_id": "f_20260827_120000",
                },
                "bsr": None,
            }
        }
        db_rows = insert_module.merge(listing, {"TEST123": detail}, max_n=0)

        self.assertEqual(retail_rows[0]["count_of_star_ratings"], "31,912")
        self.assertEqual(product_rows[0]["count_of_star_ratings"], "31,912")
        self.assertEqual(db_rows[0]["count_of_star_ratings"], "31,912")

    def test_product_list_does_not_truncate_abbreviated_listing_count(self):
        main = {
            "product_url": "https://www.flipkart.com/sample/p/itm?pid=TEST123",
            "product_id": "TEST123",
            "product_name": "Sample",
            "count_of_star_ratings": "31K",
            "crawl_datetime": "2026-08-27 12:00:00",
        }

        _retail_rows, product_rows, _jsonl_rows = build_schema_outputs(
            "tv", [main], [], [], [], "2026-08-27 12:00:00", "f_20260827_120000"
        )

        self.assertIsNone(product_rows[0]["count_of_star_ratings"])

    def test_newer_exact_detail_count_is_preserved(self):
        self.assertEqual(siel_log.best_exact_count_text("31,920", "31,912"), "31,920")


if __name__ == "__main__":
    unittest.main()
