"""Compare a single published database snapshot with the generator's source files."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from psycopg import Cursor

from commerce_hub.core import (
    NormalizedOrder,
    NormalizedRefund,
    ValidationError,
    compute_reference_metrics,
    normalize_order,
    normalize_refund,
    parse_utc_timestamp,
    read_refunds_csv,
    select_latest_orders,
    select_latest_refunds,
)

# None denotes a skipped comparison. An empty list denotes a completed comparison.
type Sections = dict[str, list[str] | None]


def _manifest_errors(
    path: Path, totals: dict[str, int], refund_rows: int | None, *, acceptance: bool
) -> list[str]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("Expected a JSON object")

    errors = []
    if acceptance:
        try:
            parse_utc_timestamp(
                manifest.get("generated_at"), field_name="generated_at", entity_type="manifest", entity_id=path.name
            )
        except ValidationError as exc:
            errors.append(str(exc))
    expected = {
        "order_count": totals["total_orders"],
        "paid_order_count": totals["paid_orders"],
        "refunded_order_count": totals["refunded_orders"],
        "refund_row_count": refund_rows,
        **{name: value for name, value in totals.items() if name.endswith("_cents")},
    }
    for name, value in expected.items():
        if name not in manifest and not acceptance:
            continue
        actual = manifest.get(name)
        if type(actual) is not int:
            errors.append(f"{name} missing or invalid, expected an integer")
        elif value is not None and actual != value:
            errors.append(f"{name} manifest={actual} expected={value}")
    return errors


def _snapshot_errors(
    expected: dict[str, NormalizedOrder] | dict[str, NormalizedRefund], rows: Cursor
) -> list[str]:
    """Pin the supplied versions to the publication, including orders and refunds with no sales impact."""
    errors = []
    seen = set()
    for row in rows:
        key = row["id"]
        seen.add(key)
        if key not in expected:
            errors.append(f"{key} missing from source snapshot")
        elif expected[key].payload_hash != row["payload_hash"]:
            errors.append(f"{key} source payload differs from published version")
    for key in sorted(expected.keys() - seen):
        errors.append(f"{key} missing from staging")
    return errors


def _measures(record: dict[str, Any]) -> dict[str, Any]:
    """Round Python ratios to the dashboard's units independently of PostgreSQL."""
    result = {}
    for field, value in record.items():
        if field in ("pre_refund_aov_cents", "post_refund_aov_cents"):
            name = field.replace("_cents", "_usd")
            result[name] = None if value is None else (value / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        elif field == "refunded_order_rate":
            result["refunded_order_rate_pct"] = (
                None if value is None else (value * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            )
        elif field != "product_name":
            result[field] = value
    return result


def _mart_errors(rows: Cursor, expected: dict, keys: tuple[str, ...]) -> list[str]:
    errors = []
    seen = set()
    for row in rows:
        key = tuple(str(row[column]) for column in keys)
        if key in seen:
            errors.append(f"{key} duplicate database key")
            continue
        seen.add(key)
        if key not in expected:
            amounts = {name: value for name, value in row.items() if name.endswith("_cents")}
            errors.append(f"{key} unexpected database key, db={amounts}")
            continue
        for field, target in _measures(expected[key]).items():
            actual = row[field]
            if target != actual:
                errors.append(f"{key} {field} expected={target} db={actual}")
    for key in sorted(expected.keys() - seen):
        errors.append(f"{key} missing database key, expected={_measures(expected[key])}")
    return errors


def _compare_publication(
    cur: Cursor,
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
    db_totals: dict[str, int],
) -> Sections:
    ref = compute_reference_metrics(orders, refunds)
    return {
        "orders.json": _snapshot_errors(
            select_latest_orders(orders), cur.execute("SELECT order_id AS id, payload_hash FROM stg.orders")
        ),
        "refunds.csv": _snapshot_errors(
            select_latest_refunds(refunds), cur.execute("SELECT refund_id AS id, payload_hash FROM stg.refunds")
        ),
        "reference totals": [
            f"{name} expected={value} db={db_totals[name]}"
            for name, value in ref["totals"].items() if value != db_totals[name]
        ],
        "mart.daily_sales": _mart_errors(
            cur.execute("SELECT * FROM mart.daily_sales"),
            ref["daily_sales"],
            ("event_date_vn", "channel", "currency"),
        ),
        "mart.daily_order_cohorts": _mart_errors(
            cur.execute(
                """
                SELECT paid_date_vn, channel, currency, paid_orders, refunded_orders,
                       merchandise_sales_cents, known_refunds_cents, cohort_net_sales_cents,
                       ROUND(pre_refund_aov_cents / 100, 2) AS pre_refund_aov_usd,
                       ROUND(post_refund_aov_cents / 100, 2) AS post_refund_aov_usd,
                       ROUND(refunded_order_rate * 100, 2) AS refunded_order_rate_pct
                FROM mart.daily_order_cohorts
                """
            ),
            ref["cohorts"],
            ("paid_date_vn", "channel", "currency"),
        ),
        "mart.product_sales": _mart_errors(
            cur.execute("SELECT * FROM mart.product_sales"),
            ref["product_sales"],
            ("paid_date_vn", "channel", "currency", "sku"),
        ),
    }


def reconcile(
    cur: Cursor,
    data_dir: Path | None,
    upper: datetime | None,
    db_totals: dict[str, int],
    *,
    acceptance: bool,
) -> Sections:
    sections: Sections = {
        "manifest.json": None,
        "orders.json": None,
        "refunds.csv": None,
        "reference totals": None,
        "mart.daily_sales": None,
        "mart.daily_order_cohorts": None,
        "mart.product_sales": None,
    }
    if data_dir is None:
        if acceptance:
            sections["acceptance"] = ["A data directory is required"]
        return sections

    files = ("orders.json", "refunds.csv", "manifest.json")
    available = {name for name in files if (data_dir / name).is_file()}
    if acceptance:
        for name in files:
            if name not in available:
                sections[name] = ["Required file missing"]
        if db_totals["total_orders"] != 10_000:
            sections["acceptance"] = [f"Expected 10000 published orders, found {db_totals['total_orders']}"]

    # Read the pair once. Only versions strictly before the publication boundary enter the marts.
    manifest_totals = db_totals
    refund_rows = None
    if {"orders.json", "refunds.csv"} <= available:
        orders = None
        refunds = None
        try:
            source = json.loads((data_dir / "orders.json").read_text(encoding="utf-8"))
            if not isinstance(source, list) or not all(isinstance(order, dict) for order in source):
                raise ValueError("Expected a JSON array of orders")
            orders = [normalize_order(order) for order in source]
        except (OSError, ValueError) as exc:
            sections["orders.json"] = [str(exc)]
        try:
            refunds = [normalize_refund(row) for row in read_refunds_csv(data_dir / "refunds.csv")]
            refund_rows = len(refunds)
        except (OSError, ValueError, csv.Error) as exc:
            sections["refunds.csv"] = [str(exc)]

        if upper is None:
            sections["reference totals"] = ["No successful publication checkpoint"]
        elif orders is not None and refunds is not None:
            eligible_orders = [order for order in orders if order.updated_at < upper]
            eligible_refunds = [refund for refund in refunds if refund.updated_at < upper]
            try:
                sections.update(_compare_publication(cur, eligible_orders, eligible_refunds, db_totals))
                # Generator manifests count the complete files, including versions deferred to a later sync.
                deferred = len(orders) != len(eligible_orders) or len(refunds) != len(eligible_refunds)
                if deferred and "manifest.json" in available:
                    manifest_totals = compute_reference_metrics(orders, refunds)["totals"]
            except ValidationError as exc:
                sections["reference totals"] = [str(exc)]

    if "manifest.json" in available:
        try:
            sections["manifest.json"] = _manifest_errors(
                data_dir / "manifest.json", manifest_totals, refund_rows, acceptance=acceptance
            )
        except (OSError, ValueError) as exc:
            sections["manifest.json"] = [str(exc)]
    return sections
