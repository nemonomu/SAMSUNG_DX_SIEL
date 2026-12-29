import csv
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "fpkt_api"))
import delivery_backfill as backfill


class DeliveryBackfillTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.api = Path(work.name)
        (self.api / "detail_curl.txt").touch()
        self.path = self.api / "results.csv"
        self.batch = "f_20261229_013004"
        self.url = "https://www.flipkart.com/model/p/itm123?pid=TVS123"
        self.stamp = datetime.fromisoformat("2026-12-29T01:31:12+05:30")
        self.value = "Delivery by Friday, 1 Jan"
        self.blank = (1, "TVS123", self.url, self.stamp, None)
        self.filled = (*self.blank[:-1], self.value)
        self.other = (2, "TVS456", self.url.replace("123", "456"), self.stamp, "existing")
        self.conn = MagicMock()
        self.cur = self.conn.cursor.return_value.__enter__.return_value
        self.cur.fetchall.return_value = [self.blank, self.other]
        self.cur.rowcount = 1
        db = patch.object(backfill, "connect_db", return_value=self.conn)
        db.start()
        self.addCleanup(db.stop)

    def collect(self, pid="TVS123"):
        payload = {"RESPONSE": {
            "pageData": {"pageContext": {"productId": pid}},
            "slots": [{"widget": {
                "type": "ATLAS_WIDGET", "widgetName": "ATLAS_DELIVERY_V2",
                "tracking": {"productId": pid}, "viewType": "pp_delivery_widget_v2",
                "data": {"dlsData": {"pp_delivery_widget_delivery_callout_v2_0": {"value": {
                    "label_0": {"value": {"text": "Delivery by"}},
                    "label_8": {"value": {"text": "Friday, 1 Jan"}},
                }}}},
            }}]}}
        with patch.object(backfill, "detail_api_response", return_value=payload) as fetch:
            backfill.collect(self.batch, self.path, self.api)
            backfill.collect(self.batch, self.path, self.api)
            if pid == "TVS123":
                fetch.assert_called_once_with(self.api, self.url)
        with self.path.open(encoding="utf-8-sig", newline="") as stream:
            return list(csv.DictReader(stream))

    def updates(self):
        return [c.args for c in self.cur.execute.call_args_list if c.args[0].startswith("UPDATE")]

    def test_resume_exact_update_and_idempotent_reapply(self):
        rows = self.collect()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["crawl_datetime"], self.stamp.isoformat())
        self.assertEqual(rows[0]["delivery_availability"], self.value)
        self.assertFalse(self.updates())
        final = [self.filled, self.other]
        self.cur.fetchall.side_effect = [[self.blank, self.other], final, final, final]
        backfill.apply(self.batch, self.path)
        backfill.apply(self.batch, self.path)
        [(sql, args)] = self.updates()
        self.assertEqual(args, (self.value, self.batch, 1, "TVS123", self.url, self.stamp))
        self.assertEqual(sql.split(" SET ")[1].split("WHERE")[0].strip(), "delivery_availability = %s")
        self.assertIn("NULLIF(BTRIM(delivery_availability), '') IS NULL", sql)
        self.assertIn("country = 'SIEL'", sql)
        self.assertIn("account_name = 'Flipkart'", sql)

    def test_wrong_product_never_saved(self):
        self.assertEqual(self.collect("OTHER"), [])
        with self.assertRaises(ValueError):
            backfill.apply(self.batch, self.path)
        self.assertFalse(self.updates())

    def test_reject_different_batch_or_changed_time(self):
        self.collect()
        with self.assertRaises(ValueError):
            backfill.apply("f_20261228_013005", self.path)
        self.cur.fetchall.return_value = [(*self.blank[:3], self.stamp.replace(hour=3), None)]
        with self.assertRaises(ValueError):
            backfill.apply(self.batch, self.path)
        self.assertFalse(self.updates())

    def test_verification_failure_exits_transaction_with_error(self):
        self.collect()
        with self.assertRaisesRegex(RuntimeError, "verification failed"):
            backfill.apply(self.batch, self.path)
        self.assertIs(self.conn.__exit__.call_args.args[0], RuntimeError)
