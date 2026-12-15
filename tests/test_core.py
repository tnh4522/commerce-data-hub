"""Unit tests for core contracts, timezone handling, versioning, and reference KPIs."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from decimal import Decimal
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

from commerce_hub.__main__ import main
from commerce_hub.core import (
    PendingRefundMove,
    ValidationError,
    VersionConflictError,
    compute_reference_metrics,
    normalize_order,
    normalize_refund,
    require_int,
    select_latest_orders,
    select_latest_refunds,
    validate_pending_refund_moves,
)
from scripts import benchmark

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures"
SCENARIOS_DIR = Path(__file__).resolve().parent.parent / "scenarios"


class CheckCommandTests(unittest.TestCase):
    def test_require_current_rejects_partial_modes(self) -> None:
        for flag in ("--sql-only", "--changes"):
            with self.subTest(flag=flag), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main(["check", "--require-current", flag])
            self.assertEqual(error.exception.code, 2)

    def test_benchmark_consumes_json_without_parsing_human_output(self) -> None:
        sync = {"orders_fetched": 10000, "refunds_fetched": 903, "new_raw": 10903,
                "orders_published": 10000, "refunds_published": 903, "pipeline_s": 1}
        totals = {"net_sales_cents": 86270000}
        report = {"db_totals": totals, "passed": True, "snapshot_status": "CURRENT", "history_status": "PASS"}
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            (source / "manifest.json").write_text(json.dumps(totals), encoding="utf-8")
            with patch.object(benchmark, "verify_seed"), patch.object(
                benchmark, "compose", side_effect=["", json.dumps(sync), json.dumps(report)]
            ) as run:
                row = next(benchmark.trial_rows(1, source))
            self.assertEqual(row["net_sales_cents"], totals["net_sales_cents"])
            command = run.call_args.args[-2]
            for flag in ("--json", "--acceptance", "--require-current"):
                self.assertIn(flag, command)


class PendingMoveTests(unittest.TestCase):
    def setUp(self) -> None:
        order = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))[0]
        line = order["items"][0]
        line.update(quantity=1, discount_cents=0)
        order["items"].append(dict(line, item_id="NEW", unit_price_cents=800))
        self.order = normalize_order(order)
        with (FIXTURES_DIR / "three_orders_refunds.csv").open(encoding="utf-8") as fh:
            self.row = next(csv.DictReader(fh))
        self.current = normalize_refund(self.row)
        self.move = normalize_refund(dict(self.row, item_id="NEW", updated_at="2026-10-06T00:00:00Z"))

    def test_retry_time_covers_all_moves_in_any_csv_order(self) -> None:
        second = normalize_refund(dict(self.row, refund_id="SECOND", amount_cents="100"))
        later = normalize_refund(dict(second.raw_payload, item_id="NEW", updated_at="2026-10-07T08:00:00+07:00"))
        eligible = {r.refund_id: r for r in (self.current, second)}
        for rows in permutations([later, self.move, self.move]):
            with self.assertRaises(PendingRefundMove) as caught:
                validate_pending_refund_moves([self.order], eligible, list(rows))
            self.assertEqual(caught.exception.entity_id, "SECOND")
            self.assertIn("Pending refund moves: 2", str(caught.exception))
            self.assertIn("upper > 2026-10-07T01:00:00+00:00", str(caught.exception))

    def test_only_a_move_needing_this_revision_holds_the_batch(self) -> None:
        current = {self.current.refund_id: self.current}
        validate_pending_refund_moves([], current, [self.move])
        validate_pending_refund_moves([self.order], {}, [self.move])
        absent = normalize_refund(dict(self.move.raw_payload, item_id="FUTURE"))
        validate_pending_refund_moves([self.order], current, [absent])
        # Compare against the version about to be published, even when its
        # line differs from the one in staging before this batch.
        future = normalize_refund(dict(self.move.raw_payload, amount_cents="500", updated_at="2026-10-07T00:00:00Z"))
        validate_pending_refund_moves([self.order], {self.move.refund_id: self.move}, [future])

    def test_conflict_at_newest_pending_time_is_independent_of_csv_order(self) -> None:
        conflict = normalize_refund(dict(self.move.raw_payload, item_id=self.current.item_id))
        correction = normalize_refund(dict(self.row, updated_at="2026-10-07T00:00:00Z"))
        current = {self.current.refund_id: self.current}
        for rows in permutations([self.move, conflict]):
            with self.assertRaises(VersionConflictError):
                validate_pending_refund_moves([self.order], current, list(rows))
            validate_pending_refund_moves([self.order], current, [*rows, correction])


class CoreContractTests(unittest.TestCase):
    def test_strict_integer_strings_preserve_validation_context(self) -> None:
        def amount(value):
            return require_int(value, field_name="amount_cents", entity_type="refund", entity_id="REF1")

        self.assertEqual(amount(" 0012 "), 12)
        self.assertEqual(amount(0), 0)
        for invalid in ("--5", "-", "²", "5.0", "1_000", "+5", "9" * 5000, True, 1.5):
            with self.subTest(value=str(invalid)[:10]):
                with self.assertRaisesRegex(ValidationError, "amount_cents") as caught:
                    amount(invalid)
                self.assertEqual((caught.exception.entity_type, caught.exception.entity_id), ("refund", "REF1"))

    def test_payment_must_be_known_by_the_update_time(self) -> None:
        order = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))[0]
        order["paid_at"] = "2026-09-30T17:05:00+07:00"
        normalized = normalize_order(order)
        self.assertEqual(normalized.paid_at, normalized.updated_at)
        order["paid_at"] = "2026-09-30T17:05:01+07:00"
        with self.assertRaisesRegex(ValidationError, "paid_at.*updated_at"):
            normalize_order(order)

    def test_three_order_hand_check_fixture(self) -> None:
        raw_orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        with (FIXTURES_DIR / "three_orders_refunds.csv").open("r", newline="", encoding="utf-8") as fh:
            raw_refunds = list(csv.DictReader(fh))

        orders = [normalize_order(o) for o in raw_orders]
        refunds = [normalize_refund(r) for r in raw_refunds]
        metrics = compute_reference_metrics(orders, refunds)

        totals = metrics["totals"]
        self.assertEqual(totals["paid_orders"], 3)
        self.assertEqual(totals["total_merchandise_cents"], 4800)
        self.assertEqual(totals["total_succeeded_refund_cents"], 600)
        self.assertEqual(totals["net_sales_cents"], 4200)
        self.assertEqual(totals["total_order_cents"], 5180)

        # Event-day sales in Vietnam timezone:
        # 2026-09-30: +$18 (ORD000001), 2026-10-01: +$30 (ORD000002 $10 + ORD000003 $20), 2026-10-02: -$6
        daily = metrics["daily_sales"]
        self.assertEqual(daily[("2026-09-30", "web", "USD")]["event_net_sales_cents"], 1800)
        self.assertEqual(daily[("2026-10-01", "web", "USD")]["event_net_sales_cents"], 1000)
        self.assertEqual(daily[("2026-10-01", "marketplace", "USD")]["event_net_sales_cents"], 2000)
        self.assertEqual(daily[("2026-10-02", "web", "USD")]["event_net_sales_cents"], -600)

        # Cohort 2026-09-30: AOV pre=$18, post=$12, refund rate 100%
        c_sep30 = metrics["cohorts"][("2026-09-30", "web", "USD")]
        self.assertEqual(c_sep30["pre_refund_aov_cents"], Decimal("1800"))
        self.assertEqual(c_sep30["post_refund_aov_cents"], Decimal("1200"))
        self.assertEqual(c_sep30["refunded_order_rate"], Decimal("1"))

        # Overall pre-refund AOV = $48 / 3 = $16 (1600 cents)
        self.assertEqual(totals["total_merchandise_cents"] / totals["paid_orders"], 1600)

    def test_multi_item_and_multi_refund_no_fan_out(self) -> None:
        order = normalize_order(
            {
                "order_id": "ORD-MULTI",
                "customer_id": "CUST-1",
                "channel": "web",
                "status": "paid",
                "created_at": "2026-10-01T01:00:00Z",
                "paid_at": "2026-10-01T01:05:00Z",
                "updated_at": "2026-10-01T01:10:00Z",
                "currency": "USD",
                "shipping_cents": 0,
                "tax_cents": 0,
                "total_cents": 3000,
                "items": [
                    {
                        "item_id": "ITM-1",
                        "sku": "SKU-A",
                        "product_name": "Item A",
                        "quantity": 1,
                        "unit_price_cents": 1000,
                        "discount_cents": 0,
                    },
                    {
                        "item_id": "ITM-2",
                        "sku": "SKU-B",
                        "product_name": "Item B",
                        "quantity": 2,
                        "unit_price_cents": 1000,
                        "discount_cents": 0,
                    },
                ],
            }
        )
        r1 = normalize_refund(
            {
                "refund_id": "REF-1",
                "order_id": "ORD-MULTI",
                "item_id": "ITM-1",
                "currency": "USD",
                "status": "succeeded",
                "amount_cents": 400,
                "refunded_at": "2026-10-02T01:00:00Z",
                "updated_at": "2026-10-02T01:05:00Z",
            }
        )
        r2 = normalize_refund(
            {
                "refund_id": "REF-2",
                "order_id": "ORD-MULTI",
                "item_id": "ITM-1",
                "currency": "USD",
                "status": "succeeded",
                "amount_cents": 600,
                "refunded_at": "2026-10-03T01:00:00Z",
                "updated_at": "2026-10-03T01:05:00Z",
            }
        )
        metrics = compute_reference_metrics([order], [r1, r2])
        self.assertEqual(metrics["totals"]["total_merchandise_cents"], 3000)
        self.assertEqual(metrics["totals"]["total_succeeded_refund_cents"], 1000)
        self.assertEqual(metrics["totals"]["net_sales_cents"], 2000)
        # Two refunds on one order still counts as 1 refunded order
        self.assertEqual(metrics["totals"]["refunded_orders"], 1)

    def test_current_sku_labels_agree_across_channels(self) -> None:
        orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        first = normalize_order(orders[0])
        orders[2]["items"][0]["sku"] = first.items[0].sku
        with self.assertRaisesRegex(ValidationError, "product_name.*SKU-001"):
            select_latest_orders([first, normalize_order(orders[2])])
        orders[2]["items"][0]["product_name"] = first.items[0].product_name
        self.assertEqual(len(select_latest_orders([first, normalize_order(orders[2])])), 2)

    def test_version_conflict_detected(self) -> None:
        raw = json.loads((SCENARIOS_DIR / "version_conflict_orders.json").read_text(encoding="utf-8"))
        orders = [normalize_order(o) for o in raw]
        orders.append(normalize_order(dict(raw[0], updated_at="2026-10-05T00:00:00Z")))
        for batch in permutations(orders):
            with self.assertRaises(VersionConflictError):
                select_latest_orders(list(batch))

    def test_conflicting_refunds_are_rejected_in_every_order(self) -> None:
        with (FIXTURES_DIR / "three_orders_refunds.csv").open(encoding="utf-8") as fh:
            row = next(csv.DictReader(fh))
        original = normalize_refund(row)
        conflict = normalize_refund(dict(row, amount_cents="500"))
        newer = normalize_refund(dict(row, updated_at="2026-10-05T00:00:00Z"))
        for batch in permutations([original, conflict, newer]):
            with self.assertRaises(VersionConflictError):
                select_latest_refunds(list(batch))
        self.assertEqual(select_latest_refunds([newer, original, original]), {newer.refund_id: newer})

    def test_refund_id_stays_with_one_order_across_versions(self) -> None:
        with (FIXTURES_DIR / "three_orders_refunds.csv").open(encoding="utf-8") as fh:
            row = next(csv.DictReader(fh))
        original = normalize_refund(row)
        updated = dict(row, updated_at="2026-10-05T00:00:00Z")
        moved = normalize_refund(dict(updated, item_id="REPLACEMENT"))
        self.assertEqual(select_latest_refunds([moved, original]), {"REF000001": moved})
        other_order = normalize_refund(dict(updated, order_id="ORD000002", item_id="ITM0000002"))
        for batch in permutations([original, other_order]):
            with self.assertRaisesRegex(ValidationError, "ORD000001.*ORD000002") as caught:
                select_latest_refunds(list(batch))
            self.assertEqual((caught.exception.entity_type, caught.exception.entity_id), ("refund", "REF000001"))

    def test_over_refund_rejected(self) -> None:
        raw_orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        with (SCENARIOS_DIR / "over_refund.csv").open("r", newline="", encoding="utf-8") as fh:
            raw_refunds = list(csv.DictReader(fh))
        with self.assertRaises(ValidationError):
            compute_reference_metrics(
                [normalize_order(o) for o in raw_orders],
                [normalize_refund(r) for r in raw_refunds],
            )

    def test_orphan_refund_rejected(self) -> None:
        raw_orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        with (SCENARIOS_DIR / "orphan_refund.csv").open("r", newline="", encoding="utf-8") as fh:
            raw_refunds = list(csv.DictReader(fh))
        with self.assertRaises(ValidationError):
            compute_reference_metrics(
                [normalize_order(o) for o in raw_orders],
                [normalize_refund(r) for r in raw_refunds],
            )

    def test_header_total_mismatch_rejected(self) -> None:
        raw_orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        bad = dict(raw_orders[0])
        bad["total_cents"] = 9999
        with self.assertRaises(ValidationError):
            normalize_order(bad)


if __name__ == "__main__":
    unittest.main()
