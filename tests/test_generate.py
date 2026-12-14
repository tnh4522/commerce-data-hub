"""Unit tests for synthetic data generator and late-refund utility."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from commerce_hub.generate import append_late_refunds, generate_dataset
from scripts.benchmark import verify_seed


class GeneratorTests(unittest.TestCase):
    def test_generate_10000_orders_and_late_refunds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            manifest = generate_dataset(data_dir, num_orders=10_000, seed=20261213)
            verify_seed(data_dir)
            self.assertEqual(manifest["order_count"], 10_000)
            self.assertGreater(manifest["paid_order_count"], 8_000)
            self.assertGreater(manifest["total_merchandise_cents"], 0)
            self.assertEqual(
                manifest["net_sales_cents"],
                manifest["total_merchandise_cents"] - manifest["total_succeeded_refund_cents"],
            )
            self.assertTrue((data_dir / "orders.json").exists())
            self.assertTrue((data_dir / "refunds.csv").exists())
            self.assertTrue((data_dir / "manifest.json").exists())

            prev_refund_cents = manifest["total_succeeded_refund_cents"]
            added = append_late_refunds(data_dir, count=3, seed=42)
            self.assertEqual(len(added), 3)
            updated_manifest = json.loads((data_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertNotIn("seed", updated_manifest)
            self.assertGreater(updated_manifest["total_succeeded_refund_cents"], prev_refund_cents)


if __name__ == "__main__":
    unittest.main()
