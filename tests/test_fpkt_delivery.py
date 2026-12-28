import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fpkt_api"))
from ops_test import delivery_availability_value


class FlipkartDeliveryTests(unittest.TestCase):
    def test_delivery_messages(self):
        def parse(*texts):
            widget = {"viewType": "default_fk_pp_delivery_widget",
                      "data": [{"text": text} for text in texts]}
            return delivery_availability_value({"RESPONSE": {"slots": [{"widget": widget}]}})

        unavailable = "Not deliverable at your location"
        self.assertEqual(parse(unavailable), unavailable)
        self.assertEqual(parse("Delivery by", "Today, 11 PM", "Installation", "By Tomorrow, 11 PM"),
                         "Delivery by Today, 11 PM")
        self.assertEqual(parse("Delivery by Tomorrow, 11 PM"), "Delivery by Tomorrow, 11 PM")
        self.assertEqual(parse(unavailable, "Delivery", "by 31 Dec, Thu"), "Delivery by 31 Dec, Thu")
        self.assertIsNone(parse("Installation", "By Tomorrow, 11 PM"))
        self.assertIsNone(parse("Delivery", "Installation", "By 31 Dec, Thu"))
