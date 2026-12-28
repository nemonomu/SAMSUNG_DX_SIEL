import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fpkt_api"))
from ops_test import detail_price_from_price_description, rupee_amounts_from_text


class FlipkartPriceTests(unittest.TestCase):
    def test_indian_mrp_does_not_become_sale_price(self):
        slot = {"price_description_1": {"value": {
            "label_2": {"value": {"UNLOCKED": {"value": {"text": "₹58,999"}}}},
            "label_1": {"value": {"text": "2,39,999"}},
        }}}
        self.assertEqual(detail_price_from_price_description(slot), {
            "final_sku_price": 58999, "original_sku_price": 239999, "savings": "75%",
        })

    def test_grouping_and_currency_prefix(self):
        for text in ("₹12,34,567", "12,34,567", "1,234,567", "1,234,567.00"):
            self.assertEqual(rupee_amounts_from_text(text, allow_plain=True), [1234567])
        self.assertEqual(rupee_amounts_from_text("2,39,999"), [])
        self.assertEqual(rupee_amounts_from_text("1,2,39,999", allow_plain=True), [])
