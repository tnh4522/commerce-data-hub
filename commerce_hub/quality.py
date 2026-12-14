"""Validate the SQL result contract before trusting individual quality checks."""

from collections import Counter
from typing import Any

from psycopg import Cursor


# Change the version and expected names together when revising 003_quality_checks.sql.
QUALITY_CHECKS_V1 = frozenset({
    "orders_have_items",
    "orders_total_matches_lines",
    "paid_orders_have_paid_at",
    "orders_timestamp_order",
    "items_valid_amounts",
    "refunds_reference_paid_orders",
    "refunds_item_belongs_to_order",
    "refunds_currency_matches_order",
    "refunds_after_payment",
    "no_item_over_refund",
    "mart_daily_sales_reconciles",
    "mart_cohorts_reconciles",
    "mart_product_sales_reconciles",
    "no_duplicate_keys",
})


class QualityContractError(ValueError):
    """The query did not return a complete, trustworthy quality report."""


def read_quality_checks(cur: Cursor, sql: str) -> list[dict[str, Any]]:
    """Execute with a dict_row cursor, rejecting missing, duplicate or malformed results."""
    cur.execute(sql)
    columns = [col.name for col in cur.description or ()]
    if sorted(columns) != ["check_name", "details", "failed_count", "passed"]:
        raise QualityContractError(f"Invalid quality columns: {columns}")

    rows = cur.fetchall()
    if cur.nextset():
        raise QualityContractError("Expected a single quality result set")
    names = Counter()
    for i, row in enumerate(rows, start=1):
        name = row["check_name"]
        if not isinstance(name, str) or not name.strip():
            raise QualityContractError(f"Missing or invalid check_name in row {i}")
        names[name] += 1
        count = row["failed_count"]
        if type(count) is not int or not 0 <= count <= 2**63 - 1:
            raise QualityContractError(f"{name}: invalid failed_count={count!r}")
        passed = row["passed"]
        if type(passed) is not bool or passed != (count == 0):
            raise QualityContractError(f"{name}: passed={passed!r} inconsistent with failed_count={count}")
        if not isinstance(row["details"], str) or not row["details"].strip():
            raise QualityContractError(f"{name}: invalid details")

    missing = QUALITY_CHECKS_V1 - names.keys()
    unknown = names.keys() - QUALITY_CHECKS_V1
    duplicates = [name for name, n in names.items() if n > 1]
    if missing or unknown or duplicates:
        raise QualityContractError(
            f"Expected {len(QUALITY_CHECKS_V1)} checks (v1), got {len(rows)}: "
            f"missing={sorted(missing)}, unknown={sorted(unknown)}, duplicates={sorted(duplicates)}"
        )
    return rows
