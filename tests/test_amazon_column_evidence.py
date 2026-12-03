import ast
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from amzn.column_evidence import rating_observation
from test_amazon_savings import ITR


def load_auto_insert():
    root = Path(__file__).resolve().parents[1]
    path = root / "amzn/run.py"
    node = next(node for node in ast.parse(path.read_text(encoding="utf-8")).body
                if isinstance(node, ast.FunctionDef) and node.name == "_auto_insert")
    namespace = {"hashlib": hashlib, "Path": Path, "os": os, "subprocess": subprocess, "sys": sys,
                 "_ROOT": str(root), "_run_log": lambda *args: None, "_run_log_path": None}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["_auto_insert"]


class AmazonIndiaColumnEvidenceTests(unittest.TestCase):
    def test_regular_batch_requires_exact_detail_and_successful_insert_receipt(self):
        auto_insert = load_auto_insert()
        asin = "B0AAZJQC94"
        listing_url = f"https://www.amazon.in/Example/dp/{asin}/ref=shelf"
        detail_url = f"https://www.amazon.in/dp/{asin}"
        snapshot = {"url": detail_url, "asins": [asin], "labels": ["4.2 out of 5 stars"]}
        observation = rating_observation(detail_url, asin, snapshot)
        self.assertEqual(observation["value"], "4.2")
        self.assertIsNone(rating_observation(detail_url, asin, {**snapshot, "asins": ["B0AAZJQC93"]}))
        self.assertIsNone(rating_observation(detail_url, asin, {**snapshot, "url": detail_url.replace(".in", ".com")}))
        self.assertIsNone(rating_observation(detail_url, asin, {**snapshot, "labels": ["No customer reviews"]}))

        batch = "a_20261130_093201"
        day = "2026-11-30"
        for product in ("tv", "ref", "ldy"):
            with self.subTest(product=product), TemporaryDirectory() as tmp:
                root = Path(tmp)
                jsonl = root / "result.jsonl"
                common = {"account_name": "amazon", "product": product, "asin": asin,
                          "batch_id": batch, "crawl_datetime": f"{day} 09:32:10"}
                rows = [{"stage": "main", "product_url": listing_url, **common},
                        {"stage": "detail", "source_url": detail_url, "_column_rating_observation": observation, **common}]
                jsonl.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
                out = root / f"evidence/SIEL/{product.upper()}/amazon/{day}/{batch}.json"
                merge_receipt = "[insert] merge: 1 rows (full) / 1 rows (listing-only)"
                dry_receipt = SimpleNamespace(returncode=0, stdout="", stderr=merge_receipt +
                                              "\n[insert] DRY_RUN DONE: total 2 rows tested and rolled back")
                success = SimpleNamespace(returncode=0, stdout="", stderr=merge_receipt +
                                          "\n[insert] DONE: total 2 rows inserted across 8 tables")
                with (patch.dict(os.environ, DX_COLUMN_EVIDENCE_DIR=str(root / "evidence")),
                      patch.dict("sys.modules", {"insert_test_retail_com": ITR}),
                      patch.object(subprocess, "run", side_effect=(dry_receipt, success))):
                    auto_insert(str(jsonl))
                    self.assertFalse(out.exists())
                    auto_insert(str(jsonl))
                exported = json.loads(out.read_bytes())
                self.assertEqual(exported["batch_id"], batch)
                self.assertEqual(exported["observations"], [dict(observation, product_url=listing_url)])
