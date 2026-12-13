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
    NormalizedOrder,
    NormalizedOrderItem,
    NormalizedRefund,
    ValidationError,
    VersionConflictError,
    canonical_payload_hash,
    compute_reference_metrics,
    normalize_order,
    normalize_refund,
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
    if not csv_path.exists():
        return []
    with csv_path.open("r", newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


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
    orders_map: dict[str, dict[str, Any]] = {}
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
        init_schema(conn, sql_dir=sql_dir)

        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
            locked = cur.fetchone()[0]
            if not locked:
                raise RuntimeError("Could not acquire pipeline advisory lock; another writer is running.")

        try:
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

            # 1. Extract from API and CSV
            client = OrdersApiClient(api_base_url)
            try:
                raw_orders = client.fetch_orders(lower=lower, upper=upper)
                raw_refunds = _read_refunds_csv(csv_path)
            except Exception as exc:
                _record_quarantine_and_fail(
                    conn,
                    run_id=run_id,
                    source_type="batch",
                    source_id="extract",
                    error_code="EXTRACT_ERROR",
                    error_message=str(exc),
                )
                raise PipelineFailureError(f"Extract failed: {exc}") from exc

            # 2. Store new raw versions (preserve existing first_seen_run_id via DO NOTHING)
            new_raw_versions = 0
            with conn.cursor() as cur:
                for order_payload in raw_orders:
                    oid = str(order_payload.get("order_id") or "<missing>")
                    updated_str = str(order_payload.get("updated_at") or upper.isoformat())
                    try:
                        from commerce_hub.core import parse_utc_timestamp

                        src_updated = parse_utc_timestamp(
                            updated_str, field_name="updated_at", entity_type="order", entity_id=oid
                        )
                    except ValidationError:
                        src_updated = upper
                    phash = canonical_payload_hash(order_payload)
                    cur.execute(
                        """
                        INSERT INTO raw.records (
                            source_type, source_id, source_updated_at, payload_hash, payload, first_seen_run_id
                        )
                        VALUES ('order', %s, %s, %s, %s, %s)
                        ON CONFLICT (source_type, source_id, source_updated_at, payload_hash) DO NOTHING
                        RETURNING id
                        """,
                        (oid, src_updated, phash, Jsonb(order_payload), run_id),
                    )
                    if cur.fetchone() is not None:
                        new_raw_versions += 1

                for refund_payload in raw_refunds:
                    rid = str(refund_payload.get("refund_id") or "<missing>")
                    updated_str = str(refund_payload.get("updated_at") or upper.isoformat())
                    try:
                        from commerce_hub.core import parse_utc_timestamp

                        src_updated = parse_utc_timestamp(
                            updated_str, field_name="updated_at", entity_type="refund", entity_id=rid
                        )
                    except ValidationError:
                        src_updated = upper
                    phash = canonical_payload_hash(refund_payload)
                    cur.execute(
                        """
                        INSERT INTO raw.records (
                            source_type, source_id, source_updated_at, payload_hash, payload, first_seen_run_id
                        )
                        VALUES ('refund', %s, %s, %s, %s, %s)
                        ON CONFLICT (source_type, source_id, source_updated_at, payload_hash) DO NOTHING
                        RETURNING id
                        """,
                        (rid, src_updated, phash, Jsonb(refund_payload), run_id),
                    )
                    if cur.fetchone() is not None:
                        new_raw_versions += 1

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

            # 3. Normalize and validate in memory from extracted payloads
            try:
                norm_orders = [normalize_order(o) for o in raw_orders]
                norm_refunds_all = [normalize_refund(r) for r in raw_refunds]
                # Refunds with updated_at >= upper wait for the next run
                norm_refunds = [r for r in norm_refunds_all if r.updated_at < upper]

                incoming_orders = select_latest_orders(norm_orders)
                incoming_refunds = select_latest_refunds(norm_refunds)

                existing_orders, existing_refunds = _load_existing_staging_state(conn)

                merged_orders = dict(existing_orders)
                orders_to_publish: list[NormalizedOrder] = []
                for oid, inc in incoming_orders.items():
                    cur_order = existing_orders.get(oid)
                    if cur_order is None:
                        merged_orders[oid] = inc
                        orders_to_publish.append(inc)
                    elif inc.updated_at > cur_order.updated_at:
                        merged_orders[oid] = inc
                        orders_to_publish.append(inc)
                    elif inc.updated_at == cur_order.updated_at and inc.payload_hash != cur_order.payload_hash:
                        raise VersionConflictError(
                            f"Version conflict on order {oid} at {inc.updated_at.isoformat()} against staged version",
                            entity_type="order",
                            entity_id=oid,
                        )

                merged_refunds = dict(existing_refunds)
                refunds_to_publish: list[NormalizedRefund] = []
                for rid, inc_r in incoming_refunds.items():
                    cur_ref = existing_refunds.get(rid)
                    if cur_ref is None:
                        merged_refunds[rid] = inc_r
                        refunds_to_publish.append(inc_r)
                    elif inc_r.updated_at > cur_ref.updated_at:
                        merged_refunds[rid] = inc_r
                        refunds_to_publish.append(inc_r)
                    elif inc_r.updated_at == cur_ref.updated_at and inc_r.payload_hash != cur_ref.payload_hash:
                        raise VersionConflictError(
                            f"Version conflict on refund {rid} at {inc_r.updated_at.isoformat()} against staged version",
                            entity_type="refund",
                            entity_id=rid,
                        )

                validate_refunds_against_orders(merged_orders, merged_refunds)

            except ValidationError as exc:
                error_code = "VERSION_CONFLICT" if isinstance(exc, VersionConflictError) else "VALIDATION_ERROR"
                _record_quarantine_and_fail(
                    conn,
                    run_id=run_id,
                    source_type=exc.entity_type or "batch",
                    source_id=exc.entity_id or "normalize",
                    error_code=error_code,
                    error_message=str(exc),
                )
                raise PipelineFailureError(f"{error_code}: {exc}") from exc

            # 4. Publish in a single atomic transaction
            quality_sql = (sql_dir / "003_quality_checks.sql").read_text(encoding="utf-8")
            try:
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
                        _record_quarantine_and_fail(
                            conn,
                            run_id=run_id,
                            source_type="batch",
                            source_id="quality_checks",
                            error_code="QUALITY_CHECK_FAILED",
                            error_message=f"Quality checks failed: {summary}",
                            quality_rows=quality_rows,
                        )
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
            except PipelineFailureError:
                raise
            except Exception as exc:
                _record_quarantine_and_fail(
                    conn,
                    run_id=run_id,
                    source_type="batch",
                    source_id="publish",
                    error_code="PUBLISH_ERROR",
                    error_message=str(exc),
                )
                raise PipelineFailureError(f"Publish failed: {exc}") from exc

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
        finally:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))
                conn.commit()
            except Exception:
                pass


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
