"""Compare a single published database snapshot with the generator's source files."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import chain
from pathlib import Path
from typing import Any

from psycopg import Cursor
from psycopg.errors import InsufficientPrivilege, InvalidSchemaName, UndefinedTable

from commerce_hub.core import (
    NormalizedOrder,
    NormalizedOrderItem,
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
from commerce_hub.history import HistoryIssue, history_issues, publication_issues
from commerce_hub.orders_contract import SnapshotError, index_snapshot, read_order_rows

# None denotes a skipped comparison. An empty list denotes a completed comparison.
type Sections = dict[str, list[str] | None]
EXAMPLE_LIMIT = 10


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


@dataclass
class Reconciliation:
    sections: Sections
    scope: str
    sources: dict[str, Mapping[str, int | str | None] | None]
    differences: list[dict[str, str]] = field(default_factory=list)
    detail_counts: dict[str, int] = field(default_factory=dict)
    history_status: str = "SKIP"
    history_issues: list[HistoryIssue] = field(default_factory=list)
    history_issue_count: int = 0
    history_note: str | None = None

    def compare_details(
        self,
        table: str,
        expected: Mapping[str, NormalizedOrder | NormalizedOrderItem | NormalizedRefund],
        rows: Iterable[dict[str, Any]],
    ) -> None:
        """Compare only the normalized business columns selected by the caller."""
        examples = []
        count = 0
        seen = set()

        def mismatch(key: str, column: str) -> None:
            nonlocal count
            count += 1
            if len(examples) < EXAMPLE_LIMIT:
                examples.append(f"{key!r} {column}")

        for row in rows:
            key = row["id"]
            seen.add(key)
            if key not in expected:
                mismatch(key, "unexpected row")
                continue
            target = expected[key]
            for column, value in row.items():
                if column not in ("id", "payload_hash") and value != getattr(target, column):
                    mismatch(key, column)
        for key in sorted(expected.keys() - seen):
            mismatch(key, "missing row")
        self.detail_counts[table] = count
        self.sections[table] = [f"{count} mismatches", *examples] if count else []

    def add_history_issue(self, issue: HistoryIssue) -> None:
        self.history_issue_count += 1
        if issue.code != "UNVERIFIED_LEGACY":
            self.history_status = "FAIL"
        if len(self.history_issues) < EXAMPLE_LIMIT:
            self.history_issues.append(issue)
        elif issue.code != "UNVERIFIED_LEGACY" and self.history_issues[-1].code == "UNVERIFIED_LEGACY":
            # A full page of unknowns must not hide the reason for failure.
            self.history_issues[-1] = issue

    def inspect_history(
        self, cur: Cursor, orders: list[NormalizedOrder], refunds: list[NormalizedRefund],
    ) -> None:
        partial = self.scope != "snapshot"
        # A savepoint keeps the read-only KPI snapshot usable for BI readers
        # without USAGE on raw, and on installations predating migration 004.
        try:
            with cur.connection.transaction():
                for issue in chain(
                    history_issues(cur.connection, orders, refunds, include_legacy=True),
                    publication_issues(
                        cur.connection,
                        order_ids=[o.order_id for o in orders] if partial else None,
                        refund_ids=[r.refund_id for r in refunds] if partial else None,
                    ),
                ):
                    self.add_history_issue(issue)
        except InsufficientPrivilege:
            self.history_note = "Insufficient privileges to verify publication history"
        except (UndefinedTable, InvalidSchemaName):
            self.history_note = "Publication history is unavailable"
        if self.history_status == "FAIL":
            return
        if self.history_issues or self.history_note or self.sections["orders.json"] or self.sections["refunds.csv"]:
            self.history_status = "UNKNOWN"
        else:
            self.history_status = "PASS"


def _compare_versions(
    report: Reconciliation,
    name: str,
    expected: dict[str, NormalizedOrder] | dict[str, NormalizedRefund],
    eligible_count: int,
    pending: list[str],
    rows: list[dict[str, Any]],
    next_lower: datetime,
    *,
    snapshot: bool,
) -> list[str]:
    """Count input rows at the cutoff, then compare the latest eligible version per ID."""
    errors = []
    seen = set()
    waiting = set(pending)
    counts = {
        "rows": eligible_count + len(pending), "distinct_ids": len(expected.keys() | waiting),
        "eligible": eligible_count, "pending": len(pending), "missing": 0,
        "hash_mismatch": 0, "missing_from_source": 0, "unverifiable": 0,
    }
    report.sources[name] = counts
    # Partial inputs and pending replacements cannot describe unrelated rows.
    report.compare_details(f"stg.{name}", expected, (r for r in rows if r["id"] in expected))

    def difference(key: str, reason: str, action: str) -> None:
        counts[reason] += 1
        report.differences.append({"source": name, "id": key, "reason": reason, "action": action})

    def replay(key: str) -> str:
        if name == "orders" and expected[key].updated_at < next_lower:
            return "sync --full"
        return "sync"

    for row in rows:
        key = row["id"]
        seen.add(key)
        if key not in expected:
            if not snapshot:
                continue
            if key in waiting:
                # The source replaced the published version with a future one.
                # The previous payload is needed to reconstruct checkpoint KPIs.
                difference(key, "unverifiable", "provide source snapshot at checkpoint")
            else:
                difference(key, "missing_from_source", "verify snapshot completeness")
                errors.append(f"{key} missing from source snapshot")
        elif expected[key].payload_hash != row["payload_hash"]:
            if expected[key].updated_at <= row["updated_at"]:
                action = "correct source with a newer updated_at"
            else:
                action = replay(key)
            difference(key, "hash_mismatch", action)
            errors.append(f"{key} source payload differs from published version")
    for key in sorted(expected.keys() - seen):
        difference(key, "missing", replay(key))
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
        else:
            result[field] = value
    return result


def _row_errors(rows: Cursor, expected: dict, keys: tuple[str, ...]) -> list[str]:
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
            if target != actual and field == "product_name":
                errors.append(f"{key} product_name mismatch")
            elif target != actual:
                errors.append(f"{key} {field} expected={target} db={actual}")
    for key in sorted(expected.keys() - seen):
        errors.append(f"{key} missing database key")
    return errors


def _compare_publication(
    cur: Cursor,
    orders: list[NormalizedOrder],
    refunds: list[NormalizedRefund],
    db_totals: dict[str, int],
) -> Sections:
    ref = compute_reference_metrics(orders, refunds)
    return {
        "reference totals": [
            f"{name} expected={value} db={db_totals[name]}"
            for name, value in ref["totals"].items() if value != db_totals[name]
        ],
        "mart.daily_sales": _row_errors(
            cur.execute("SELECT * FROM mart.daily_sales"),
            ref["daily_sales"],
            ("event_date_vn", "channel", "currency"),
        ),
        "mart.daily_order_cohorts": _row_errors(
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
        "mart.product_sales": _row_errors(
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
    changes_only: bool,
    lookback: timedelta,
) -> Reconciliation:
    sections: Sections = {
        "manifest.json": None,
        "orders.json": None,
        "refunds.csv": None,
        "stg.orders": None,
        "stg.order_items": None,
        "stg.refunds": None,
        "reference totals": None,
        "mart.daily_sales": None,
        "mart.daily_order_cohorts": None,
        "mart.product_sales": None,
    }
    report = Reconciliation(sections, "sql_only", {"orders": None, "refunds": None})
    if data_dir is None:
        if acceptance:
            sections["acceptance"] = ["A data directory is required"]
        return report

    files = ("orders.json", "refunds.csv", "manifest.json")
    available = {name for name in files if (data_dir / name).is_file()}
    snapshot = not changes_only and {"orders.json", "refunds.csv"} <= available
    report.scope = "snapshot" if snapshot else ("changes" if changes_only else "incomplete")
    if changes_only and not available.intersection(files[:2]):
        sections["changes"] = ["At least one source file is required"]
    if acceptance:
        for name in files:
            if name not in available:
                sections[name] = ["Required file missing"]
        if db_totals["total_orders"] != 10_000:
            sections["acceptance"] = [f"Expected 10000 published orders, found {db_totals['total_orders']}"]

    orders = refunds = None
    if "orders.json" in available:
        source = None
        try:
            source = read_order_rows(data_dir / "orders.json")
            if not changes_only:
                index_snapshot(source)
            orders = [normalize_order(order) for order in source]
        except SnapshotError as exc:
            sections["orders.json"] = [str(exc)]
            report.sources["orders"] = exc.source_summary(source)
        except (OSError, ValueError) as exc:
            sections["orders.json"] = [str(exc)]

    if upper is None:
        if available.intersection(files[:2]):
            sections["reference totals"] = ["No successful publication checkpoint"]
        return report

    if "refunds.csv" in available:
        try:
            refunds = [normalize_refund(row) for row in read_refunds_csv(data_dir / "refunds.csv")]
        except (OSError, ValueError, csv.Error) as exc:
            sections["refunds.csv"] = [str(exc)]

    eligible_orders = [o for o in orders or [] if o.updated_at < upper]
    eligible_refunds = [r for r in refunds or [] if r.updated_at < upper]
    if available.intersection(files[:2]):
        report.inspect_history(cur, eligible_orders, eligible_refunds)

    if orders is not None:
        try:
            latest_orders = select_latest_orders(eligible_orders)
            sections["orders.json"] = _compare_versions(
                report, "orders", latest_orders, len(eligible_orders),
                [o.order_id for o in orders if o.updated_at >= upper],
                cur.execute("""
                    SELECT order_id AS id, customer_id, channel, status, created_at, paid_at, updated_at,
                           currency, shipping_cents, tax_cents, total_cents, payload_hash
                    FROM stg.orders ORDER BY order_id
                """).fetchall(),
                upper - lookback, snapshot=snapshot,
            )
            items = {item.item_id: item for order in latest_orders.values() for item in order.items}
            rows = cur.execute("""
                SELECT item_id AS id, order_id, sku, product_name, quantity, unit_price_cents, discount_cents
                FROM stg.order_items ORDER BY item_id
            """)
            report.compare_details("stg.order_items", items, (
                row for row in rows if row["order_id"] in latest_orders or row["id"] in items
            ))
        except ValidationError as exc:
            sections["orders.json"] = [str(exc)]

    if refunds is not None:
        try:
            sections["refunds.csv"] = _compare_versions(
                report, "refunds", select_latest_refunds(eligible_refunds), len(eligible_refunds),
                [r.refund_id for r in refunds if r.updated_at >= upper],
                cur.execute("""
                    SELECT refund_id AS id, order_id, item_id, currency, status, amount_cents,
                           refunded_at, updated_at, payload_hash
                    FROM stg.refunds ORDER BY refund_id
                """).fetchall(),
                upper - lookback, snapshot=snapshot,
            )
        except ValidationError as exc:
            sections["refunds.csv"] = [str(exc)]

    if not snapshot or orders is None or refunds is None:
        return report

    # Never compare whole-database KPIs to a known subset. Keep individual
    # discrepancies visible even when the complete totals are unknowable.
    if any(d["reason"] in ("unverifiable", "missing_from_source") for d in report.differences):
        report.scope = "incomplete"
        for name, counts in report.sources.items():
            filename = "orders.json" if name == "orders" else "refunds.csv"
            if counts and counts["unverifiable"] and not sections[filename]:
                sections[filename] = None
        if acceptance:
            sections["acceptance"] = ["Checkpoint source versions unavailable"]
        return report

    try:
        sections.update(_compare_publication(cur, eligible_orders, eligible_refunds, db_totals))
    except ValidationError as exc:
        sections["reference totals"] = [str(exc)]

    if "manifest.json" in available:
        try:
            # A generator manifest describes the entire snapshot, including future versions.
            deferred = len(orders) != len(eligible_orders) or len(refunds) != len(eligible_refunds)
            totals = compute_reference_metrics(orders, refunds)["totals"] if deferred else db_totals
            sections["manifest.json"] = _manifest_errors(
                data_dir / "manifest.json", totals, len(refunds), acceptance=acceptance
            )
        except (OSError, ValueError) as exc:
            sections["manifest.json"] = [str(exc)]
    return report
