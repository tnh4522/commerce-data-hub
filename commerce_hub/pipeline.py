"""ETL pipeline: extract, raw versioning, normalize/validate, atomic publish, and check."""

from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commerce_hub.core import (
    REFUND_CSV_FIELDS,
    NormalizedOrder,
    NormalizedOrderItem,
    NormalizedRefund,
    ValidationError,
    VersionConflictError,
    canonical_payload_hash,
    compute_reference_metrics,
    normalize_order,
    normalize_refund,
    parse_utc_timestamp,
    select_latest_orders,
    select_latest_refunds,
    validate_refunds_against_orders,
)
from commerce_hub.http_client import OrdersApiClient

ADVISORY_LOCK_ID = 724001
EPOCH_UTC = datetime(1970, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
LOOKBACK_HOURS = 48
SOURCE_NAME = "commerce_hub"

SQL_DIR = Path(__file__).resolve().parent.parent / "sql"


class PipelineFailureError(RuntimeError):
    """Raised when pipeline validation or quality checks fail."""


@dataclass(frozen=True)
class SyncResult:
    run_id: int
    status: str
    orders_fetched: int
    refunds_fetched: int
    new_raw_versions: int
    orders_published: int
    refunds_published: int
    window_lower: datetime
    window_upper: datetime


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def init_schema(conn: psycopg.Connection[Any], sql_dir: Path = SQL_DIR) -> None:
    """Apply schema and mart views idempotently."""
    schema_sql = (sql_dir / "001_schema.sql").read_text(encoding="utf-8")
    marts_sql = (sql_dir / "002_marts.sql").read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(schema_sql)
        cur.execute(marts_sql)
    conn.commit()


def _read_refunds_csv(csv_path: Path) -> list[dict[str, Any]]:
    with csv_path.open("r", newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh, strict=True)
        if sorted(reader.fieldnames or []) != sorted(REFUND_CSV_FIELDS):
            raise ValueError(f"Invalid refunds CSV header. Expected {', '.join(REFUND_CSV_FIELDS)}")
        rows = list(reader)
        if any(None in row or None in row.values() for row in rows):
            raise ValueError("Refund CSV row does not match header")
        return rows


def _record_quarantine_and_fail(
    conn: psycopg.Connection[Any],
    *,
    run_id: int,
    source_type: str,
    source_id: str,
    error_code: str,
    error_message: str,
    raw_payload: dict[str, Any] | None = None,
    quality_rows: list[dict[str, Any]] | None = None,
) -> None:
    conn.rollback()
    with conn.cursor() as cur:
        if quality_rows:
            for row in quality_rows:
                cur.execute(
                    """
                    INSERT INTO ops.quality_results (run_id, check_name, passed, failed_count, details)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (run_id, row["check_name"], row["passed"], row["failed_count"], row["details"]),
                )
        cur.execute(
            """
            INSERT INTO ops.quarantine (run_id, source_type, source_id, error_code, error_message, raw_payload)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                run_id,
                source_type,
                source_id,
                error_code,
                error_message,
                Jsonb(raw_payload) if raw_payload is not None else None,
            ),
        )
        cur.execute(
            """
            UPDATE ops.pipeline_runs
            SET status = 'failed',
                finished_at = NOW(),
                error_message = %s
            WHERE run_id = %s
            """,
            (error_message, run_id),
        )
    conn.commit()


def _load_existing_staging_state(
    conn: psycopg.Connection[Any],
) -> tuple[dict[str, NormalizedOrder], dict[str, NormalizedRefund]]:
    """Load current staged orders, items, and refunds for cross-entity & version validation."""
    orders_map: dict[str, NormalizedOrder] = {}
    items_by_order: dict[str, list[NormalizedOrderItem]] = {}

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT item_id, order_id, sku, product_name, quantity, unit_price_cents, discount_cents
            FROM stg.order_items
            """
        )
        for row in cur.fetchall():
            items_by_order.setdefault(row["order_id"], []).append(
                NormalizedOrderItem(
                    item_id=row["item_id"],
                    order_id=row["order_id"],
                    sku=row["sku"],
                    product_name=row["product_name"],
                    quantity=int(row["quantity"]),
                    unit_price_cents=int(row["unit_price_cents"]),
                    discount_cents=int(row["discount_cents"]),
                )
            )

        cur.execute(
            """
            SELECT order_id, customer_id, channel, status, created_at, paid_at, updated_at,
                   currency, shipping_cents, tax_cents, total_cents, payload_hash
            FROM stg.orders
            """
        )
        for row in cur.fetchall():
            oid = row["order_id"]
            orders_map[oid] = NormalizedOrder(
                order_id=oid,
                customer_id=row["customer_id"],
                channel=row["channel"],
                status=row["status"],
                created_at=_ensure_utc(row["created_at"]),
                paid_at=_ensure_utc(row["paid_at"]) if row["paid_at"] else None,
                updated_at=_ensure_utc(row["updated_at"]),
                currency=row["currency"],
                shipping_cents=int(row["shipping_cents"]),
                tax_cents=int(row["tax_cents"]),
                total_cents=int(row["total_cents"]),
                items=tuple(items_by_order.get(oid, ())),
                payload_hash=row["payload_hash"],
                raw_payload={},
            )

        refunds_map: dict[str, NormalizedRefund] = {}
        cur.execute(
            """
            SELECT refund_id, order_id, item_id, currency, status, amount_cents,
                   refunded_at, updated_at, payload_hash
            FROM stg.refunds
            """
        )
        for row in cur.fetchall():
            rid = row["refund_id"]
            refunds_map[rid] = NormalizedRefund(
                refund_id=rid,
                order_id=row["order_id"],
                item_id=row["item_id"],
                currency=row["currency"],
                status=row["status"],
                amount_cents=int(row["amount_cents"]),
                refunded_at=_ensure_utc(row["refunded_at"]),
                updated_at=_ensure_utc(row["updated_at"]),
                payload_hash=row["payload_hash"],
                raw_payload={},
            )

    return orders_map, refunds_map


def _store_raw_versions(
    conn: psycopg.Connection[Any],
    source_type: str,
    records: list[dict[str, Any]],
    run_id: int,
    upper: datetime,
) -> int:
    inserted = 0
    with conn.cursor() as cur:
        for payload in records:
            source_id = str(payload.get(f"{source_type}_id") or "<missing>")
            try:
                updated_at = parse_utc_timestamp(
                    payload.get("updated_at"), field_name="updated_at", entity_type=source_type, entity_id=source_id
                )
            except ValidationError:
                # Preserve malformed records for diagnostics before normalization rejects them.
                updated_at = upper
            cur.execute(
                """
                INSERT INTO raw.records (
                    source_type, source_id, source_updated_at, payload_hash, payload, first_seen_run_id
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (source_type, source_id, source_updated_at, payload_hash) DO NOTHING
                """,
                (source_type, source_id, updated_at, canonical_payload_hash(payload), Jsonb(payload), run_id),
            )
            inserted += cur.rowcount
    return inserted


def run_sync(
    database_url: str,
    api_base_url: str,
    data_dir: Path,
    *,
    full: bool = False,
    upper_override: datetime | None = None,
    refunds_csv_path: Path | None = None,
    sql_dir: Path = SQL_DIR,
) -> SyncResult:
    """Execute one full extract -> raw -> validate -> publish cycle."""
    csv_path = refunds_csv_path or (data_dir / "refunds.csv")

    with psycopg.connect(database_url) as conn:
        # The session lock spans schema setup and all commits until this connection closes.
        locked = conn.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,)).fetchone()[0]
        if not locked:
            raise PipelineFailureError("Could not acquire pipeline advisory lock; another writer is running.")
        init_schema(conn, sql_dir=sql_dir)

        # Only a disconnected writer can have left a running row while we own the lock.
        conn.execute(
            """
            WITH interrupted AS (
                UPDATE ops.pipeline_runs
                SET status = 'failed', finished_at = NOW(), error_message = 'Writer interrupted before completion'
                WHERE status = 'running'
                RETURNING run_id, error_message
            )
            INSERT INTO ops.quarantine (run_id, source_type, source_id, error_code, error_message)
            SELECT run_id, 'batch', 'recovery', 'INTERRUPTED', error_message FROM interrupted
            """
        )
        upper = _ensure_utc(upper_override or datetime.now(timezone.utc).replace(microsecond=0))
        with conn.cursor() as cur:
            cur.execute(
                "SELECT last_successful_upper FROM ops.checkpoints WHERE source_name = %s",
                (SOURCE_NAME,),
            )
            row = cur.fetchone()
            if full or row is None:
                lower = EPOCH_UTC
                mode = "full"
            else:
                checkpoint_dt = _ensure_utc(row[0])
                lower = max(EPOCH_UTC, checkpoint_dt - timedelta(hours=LOOKBACK_HOURS))
                mode = "incremental"

            cur.execute(
                """
                INSERT INTO ops.pipeline_runs (status, mode, window_lower, window_upper)
                VALUES ('running', %s, %s, %s)
                RETURNING run_id
                """,
                (mode, lower, upper),
            )
            run_id = int(cur.fetchone()[0])
        conn.commit()

        stage = "extract"
        quality_rows = None
        try:
            client = OrdersApiClient(api_base_url)
            raw_orders = client.fetch_orders(lower=lower, upper=upper)
            raw_refunds = _read_refunds_csv(csv_path)

            stage = "raw"
            new_raw_versions = _store_raw_versions(conn, "order", raw_orders, run_id, upper)
            new_raw_versions += _store_raw_versions(conn, "refund", raw_refunds, run_id, upper)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE ops.pipeline_runs
                    SET orders_fetched = %s,
                        refunds_fetched = %s,
                        new_raw_versions = %s
                    WHERE run_id = %s
                    """,
                    (len(raw_orders), len(raw_refunds), new_raw_versions, run_id),
                )
            conn.commit()

            stage = "normalize"
            norm_orders = [normalize_order(o) for o in raw_orders]
            norm_refunds = [normalize_refund(r) for r in raw_refunds]
            existing_orders, existing_refunds = _load_existing_staging_state(conn)
            merged_orders = select_latest_orders([*existing_orders.values(), *norm_orders])
            eligible_refunds = [r for r in norm_refunds if r.updated_at < upper]
            merged_refunds = select_latest_refunds([*existing_refunds.values(), *eligible_refunds])
            validate_refunds_against_orders(merged_orders, merged_refunds)

            orders_to_publish = [
                order for key, order in merged_orders.items()
                if key not in existing_orders or order.updated_at > existing_orders[key].updated_at
            ]
            refunds_to_publish = [
                refund for key, refund in merged_refunds.items()
                if key not in existing_refunds or refund.updated_at > existing_refunds[key].updated_at
            ]

            stage = "read_sql"
            quality_sql = (sql_dir / "003_quality_checks.sql").read_text(encoding="utf-8")
            stage = "publish"
            with conn.cursor(row_factory=dict_row) as cur:
                for order in orders_to_publish:
                    cur.execute(
                        """
                        INSERT INTO stg.orders (
                            order_id, customer_id, channel, status, created_at, paid_at, updated_at,
                            currency, shipping_cents, tax_cents, total_cents, payload_hash, published_run_id
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (order_id) DO UPDATE SET
                            customer_id = EXCLUDED.customer_id,
                            channel = EXCLUDED.channel,
                            status = EXCLUDED.status,
                            created_at = EXCLUDED.created_at,
                            paid_at = EXCLUDED.paid_at,
                            updated_at = EXCLUDED.updated_at,
                            currency = EXCLUDED.currency,
                            shipping_cents = EXCLUDED.shipping_cents,
                            tax_cents = EXCLUDED.tax_cents,
                            total_cents = EXCLUDED.total_cents,
                            payload_hash = EXCLUDED.payload_hash,
                            published_run_id = EXCLUDED.published_run_id
                        WHERE EXCLUDED.updated_at > stg.orders.updated_at
                        """,
                        (
                            order.order_id,
                            order.customer_id,
                            order.channel,
                            order.status,
                            order.created_at,
                            order.paid_at,
                            order.updated_at,
                            order.currency,
                            order.shipping_cents,
                            order.tax_cents,
                            order.total_cents,
                            order.payload_hash,
                            run_id,
                        ),
                    )
                    item_ids = [item.item_id for item in order.items]
                    for item in order.items:
                        cur.execute(
                            """
                            INSERT INTO stg.order_items (
                                item_id, order_id, sku, product_name, quantity,
                                unit_price_cents, discount_cents, published_run_id
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (item_id) DO UPDATE SET
                                order_id = EXCLUDED.order_id,
                                sku = EXCLUDED.sku,
                                product_name = EXCLUDED.product_name,
                                quantity = EXCLUDED.quantity,
                                unit_price_cents = EXCLUDED.unit_price_cents,
                                discount_cents = EXCLUDED.discount_cents,
                                published_run_id = EXCLUDED.published_run_id
                            """,
                            (
                                item.item_id,
                                item.order_id,
                                item.sku,
                                item.product_name,
                                item.quantity,
                                item.unit_price_cents,
                                item.discount_cents,
                                run_id,
                            ),
                        )
                    cur.execute(
                        """
                        DELETE FROM stg.order_items
                        WHERE order_id = %s AND NOT (item_id = ANY(%s))
                        """,
                        (order.order_id, item_ids),
                    )

                for refund in refunds_to_publish:
                    cur.execute(
                        """
                        INSERT INTO stg.refunds (
                            refund_id, order_id, item_id, currency, status,
                            amount_cents, refunded_at, updated_at, payload_hash, published_run_id
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (refund_id) DO UPDATE SET
                            order_id = EXCLUDED.order_id,
                            item_id = EXCLUDED.item_id,
                            currency = EXCLUDED.currency,
                            status = EXCLUDED.status,
                            amount_cents = EXCLUDED.amount_cents,
                            refunded_at = EXCLUDED.refunded_at,
                            updated_at = EXCLUDED.updated_at,
                            payload_hash = EXCLUDED.payload_hash,
                            published_run_id = EXCLUDED.published_run_id
                        WHERE EXCLUDED.updated_at > stg.refunds.updated_at
                        """,
                        (
                            refund.refund_id,
                            refund.order_id,
                            refund.item_id,
                            refund.currency,
                            refund.status,
                            refund.amount_cents,
                            refund.refunded_at,
                            refund.updated_at,
                            refund.payload_hash,
                            run_id,
                        ),
                    )

                # Run 14 SQL quality checks inside the same transaction
                cur.execute(quality_sql)
                quality_rows = cur.fetchall()
                failed_checks = [r for r in quality_rows if not r["passed"]]
                if failed_checks:
                    summary = "; ".join(f"{r['check_name']}({r['failed_count']})" for r in failed_checks)
                    raise PipelineFailureError(f"Quality checks failed: {summary}")

                for row in quality_rows:
                    cur.execute(
                        """
                        INSERT INTO ops.quality_results (run_id, check_name, passed, failed_count, details)
                        VALUES (%s, %s, %s, %s, %s)
                        """,
                        (run_id, row["check_name"], row["passed"], row["failed_count"], row["details"]),
                    )

                cur.execute(
                    """
                    INSERT INTO ops.checkpoints (source_name, last_successful_upper, updated_at, run_id)
                    VALUES (%s, %s, NOW(), %s)
                    ON CONFLICT (source_name) DO UPDATE SET
                        last_successful_upper = EXCLUDED.last_successful_upper,
                        updated_at = NOW(),
                        run_id = EXCLUDED.run_id
                    """,
                    (SOURCE_NAME, upper, run_id),
                )
                cur.execute(
                    """
                    UPDATE ops.pipeline_runs
                    SET status = 'success',
                        finished_at = NOW()
                    WHERE run_id = %s
                    """,
                    (run_id,),
                )
            conn.commit()
        except Exception as exc:
            source_type, source_id = "batch", stage
            error_code = f"{stage.upper()}_ERROR"
            failed_results = None
            if isinstance(exc, ValidationError):
                error_code = "VERSION_CONFLICT" if isinstance(exc, VersionConflictError) else "VALIDATION_ERROR"
                source_type = exc.entity_type or source_type
                source_id = exc.entity_id or source_id
            elif isinstance(exc, PipelineFailureError):
                source_id = "quality_checks"
                error_code = "QUALITY_CHECK_FAILED"
                failed_results = quality_rows
            message = f"{error_code} ({stage}): {exc}"
            if not conn.closed:
                _record_quarantine_and_fail(
                    conn,
                    run_id=run_id,
                    source_type=source_type,
                    source_id=source_id,
                    error_code=error_code,
                    error_message=message,
                    quality_rows=failed_results,
                )
            raise PipelineFailureError(message) from exc

        return SyncResult(
            run_id=run_id,
            status="success",
            orders_fetched=len(raw_orders),
            refunds_fetched=len(raw_refunds),
            new_raw_versions=new_raw_versions,
            orders_published=len(orders_to_publish),
            refunds_published=len(refunds_to_publish),
            window_lower=lower,
            window_upper=upper,
        )


def run_check(
    database_url: str,
    *,
    data_dir: Path | None = None,
    sql_dir: Path = SQL_DIR,
) -> dict[str, Any]:
    """Run 14 SQL quality checks and optionally reconcile against manifest.json & reference metrics."""
    quality_sql = (sql_dir / "003_quality_checks.sql").read_text(encoding="utf-8")
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(quality_sql)
            checks = cur.fetchall()

            cur.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM stg.orders)::BIGINT AS total_orders,
                    COUNT(*)::BIGINT AS paid_orders,
                    COALESCE(SUM(merchandise_cents), 0)::BIGINT AS total_merchandise_cents,
                    COALESCE(SUM(shipping_cents), 0)::BIGINT AS total_shipping_cents,
                    COALESCE(SUM(tax_cents), 0)::BIGINT AS total_tax_cents,
                    COALESCE(SUM(total_cents), 0)::BIGINT AS total_order_cents,
                    COALESCE(SUM(known_refunds_cents), 0)::BIGINT AS total_succeeded_refund_cents,
                    COALESCE(SUM(cohort_net_sales_cents), 0)::BIGINT AS net_sales_cents,
                    COALESCE(SUM(CASE WHEN has_refund THEN 1 ELSE 0 END), 0)::BIGINT AS refunded_orders
                FROM mart.order_metrics
                """
            )
            db_totals = dict(cur.fetchone())

    failed_checks = [c for c in checks if not c["passed"]]
    reconciliation_errors: list[str] = []

    if data_dir is not None:
        manifest_path = data_dir / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            comparisons = [
                ("total_orders", manifest.get("order_count"), db_totals["total_orders"]),
                ("paid_orders", manifest.get("paid_order_count"), db_totals["paid_orders"]),
                ("refunded_orders", manifest.get("refunded_order_count"), db_totals["refunded_orders"]),
                ("total_merchandise_cents", manifest.get("total_merchandise_cents"), db_totals["total_merchandise_cents"]),
                ("total_shipping_cents", manifest.get("total_shipping_cents"), db_totals["total_shipping_cents"]),
                ("total_tax_cents", manifest.get("total_tax_cents"), db_totals["total_tax_cents"]),
                ("total_order_cents", manifest.get("total_order_cents"), db_totals["total_order_cents"]),
                (
                    "total_succeeded_refund_cents",
                    manifest.get("total_succeeded_refund_cents"),
                    db_totals["total_succeeded_refund_cents"],
                ),
                ("net_sales_cents", manifest.get("net_sales_cents"), db_totals["net_sales_cents"]),
            ]
            for label, expected, actual in comparisons:
                if expected is not None and int(expected) != int(actual):
                    reconciliation_errors.append(f"{label}: manifest={expected} != db={actual}")

        orders_path = data_dir / "orders.json"
        refunds_path = data_dir / "refunds.csv"
        if orders_path.exists() and refunds_path.exists():
            raw_orders = json.loads(orders_path.read_text(encoding="utf-8"))
            raw_refunds = _read_refunds_csv(refunds_path)
            ref = compute_reference_metrics(
                [normalize_order(o) for o in raw_orders],
                [normalize_refund(r) for r in raw_refunds],
            )
            for key, expected_val in ref["totals"].items():
                if int(expected_val) != int(db_totals[key]):
                    reconciliation_errors.append(f"ref.{key}: python={expected_val} != db={db_totals[key]}")

    return {
        "passed": len(failed_checks) == 0 and len(reconciliation_errors) == 0,
        "checks": checks,
        "failed_checks": failed_checks,
        "db_totals": db_totals,
        "reconciliation_errors": reconciliation_errors,
    }


def get_env_database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://hub_admin:hub_admin_password@localhost:5432/commerce")


def get_env_api_url() -> str:
    return os.environ.get("API_BASE_URL", "http://localhost:8080")


def get_env_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "data"))
