"""ETL pipeline: extract, raw versioning, normalize/validate, atomic publish, and check."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from commerce_hub.core import (
    NormalizedOrder,
    NormalizedOrderItem,
    NormalizedRefund,
    PendingRefundMove,
    ValidationError,
    VersionConflictError,
    canonical_payload_hash,
    normalize_order,
    normalize_refund,
    parse_utc_timestamp,
    read_refunds_csv,
    select_latest_orders,
    select_latest_refunds,
    validate_pending_refund_moves,
    validate_refunds_against_orders,
)
from commerce_hub.history import HistoryIssue, check_history, record_publication
from commerce_hub.http_client import OrdersApiClient
from commerce_hub.orders_contract import InvalidOrderTimestamp, SnapshotError
from commerce_hub.quality import QUALITY_CHECKS_V1, QualityContractError, read_quality_checks
from commerce_hub.reconciliation import reconcile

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
    refunds_pending: int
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
    history_sql = (sql_dir / "004_accepted_history.sql").read_text(encoding="utf-8")
    reconciliation_sql = (sql_dir / "005_reconciliation.sql").read_text(encoding="utf-8")
    guard_sql = (sql_dir / "006_publication_guard.sql").read_text(encoding="utf-8")
    with conn.cursor() as cur:
        cur.execute(schema_sql)
        cur.execute(history_sql)
        cur.execute(reconciliation_sql)
        cur.execute(guard_sql)
        # Expose the same versioned contract to standalone SQL and Metabase.
        # Never infer the expected names from potentially incomplete run results.
        cur.execute(
            sql.SQL("CREATE OR REPLACE VIEW ops.quality_checks_v1 AS SELECT unnest({}::text[]) AS check_name")
            .format(sql.Literal(sorted(QUALITY_CHECKS_V1)))
        )
        cur.execute(marts_sql)
        cur.execute((sql_dir / "007_dashboard_access.sql").read_text(encoding="utf-8"))
    conn.commit()


def _publication(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """Read the same decision as BI. A read-only check must never install the view."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT to_regclass('ops.publication_guard') IS NOT NULL AS ready")
        if cur.fetchone()["ready"]:
            cur.execute("SELECT run_id, window_upper, issue FROM ops.publication_guard")
            row = cur.fetchone()
            if row is not None:
                return row
    return {"run_id": None, "window_upper": None, "issue": {"code": "GUARD_UNAVAILABLE"}}


def _publication_error(issue: dict[str, Any]) -> str:
    return "PUBLICATION_ERROR " + json.dumps(issue, sort_keys=True)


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
    refunds_pending: int | None = None,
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
                orders_published = 0, refunds_published = 0, refunds_pending = %s,
                finished_at = NOW(),
                error_message = %s
            WHERE run_id = %s
            """,
            (refunds_pending, error_message, run_id),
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
) -> int:
    inserted = 0
    with conn.cursor() as cur:
        for payload in records:
            source_id = str(payload.get(f"{source_type}_id") or "").strip() or "<missing>"
            digest = canonical_payload_hash(payload)
            try:
                updated_at = parse_utc_timestamp(
                    payload.get("updated_at"), field_name="updated_at", entity_type=source_type, entity_id=source_id
                )
            except ValidationError:
                updated_at = None
            cur.execute(
                """
                INSERT INTO raw.records (
                    source_type, source_id, source_updated_at, payload_hash, payload, first_seen_run_id
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """,
                (source_type, source_id, updated_at, digest, Jsonb(payload), run_id),
            )
            inserted += cur.rowcount
            if updated_at is None:
                cur.execute(
                    """
                    INSERT INTO raw.invalid_observations (run_id, record_id)
                    SELECT %s, id FROM raw.records
                    WHERE source_type = %s AND source_id = %s AND payload_hash = %s
                      AND source_updated_at IS NULL
                    ON CONFLICT DO NOTHING
                    """,
                    (run_id, source_type, source_id, digest),
                )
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
        publication = _publication(conn)
        issue = publication["issue"]
        checkpoint_dt = _ensure_utc(publication["window_upper"]) if publication["window_upper"] else None
        with conn.cursor() as cur:
            if issue:
                # No extraction window is safe. Record an empty attempt for diagnostics.
                lower = upper
                mode = "full" if full else "incremental"
            elif full or checkpoint_dt is None:
                lower = EPOCH_UTC
                mode = "full"
            else:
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

        if issue:
            message = _publication_error(issue)
            _record_quarantine_and_fail(
                conn, run_id=run_id, source_type=issue.get("source_type", "batch"),
                source_id=issue.get("source_id", SOURCE_NAME),
                error_code="PUBLICATION_ERROR", error_message=message,
            )
            raise PipelineFailureError(message)

        stage = "window"
        quality_rows = None
        refunds_pending = None
        try:
            if checkpoint_dt is not None and upper < checkpoint_dt:
                raise ValueError(
                    f"Refusing to move checkpoint backwards: upper={upper.isoformat()} "
                    f"last_successful_upper={checkpoint_dt.isoformat()}"
                )
            stage = "extract"
            client = OrdersApiClient(api_base_url)
            try:
                raw_orders = client.fetch_orders(lower=lower, upper=upper)
            except InvalidOrderTimestamp as exc:
                # An incomplete page cannot be published. Persist only the offending row.
                stage = "raw"
                inserted = _store_raw_versions(conn, "order", [exc.order], run_id)
                conn.execute(
                    "UPDATE ops.pipeline_runs SET new_raw_versions = %s WHERE run_id = %s", (inserted, run_id)
                )
                conn.commit()
                stage = "extract"
                raise
            raw_refunds = read_refunds_csv(csv_path)

            stage = "raw"
            new_raw_versions = _store_raw_versions(conn, "order", raw_orders, run_id)
            new_raw_versions += _store_raw_versions(conn, "refund", raw_refunds, run_id)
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
            eligible_refunds = [r for r in norm_refunds if r.updated_at < upper]
            pending_refunds = [r for r in norm_refunds if r.updated_at >= upper]
            refunds_pending = len(pending_refunds)
            check_history(conn, norm_orders, eligible_refunds)
            existing_orders, existing_refunds = _load_existing_staging_state(conn)
            merged_orders = select_latest_orders([*existing_orders.values(), *norm_orders])
            merged_refunds = select_latest_refunds([*existing_refunds.values(), *eligible_refunds])

            orders_to_publish = [
                order for key, order in merged_orders.items()
                if key not in existing_orders or order.updated_at > existing_orders[key].updated_at
            ]
            validate_pending_refund_moves(orders_to_publish, merged_refunds, pending_refunds)
            validate_refunds_against_orders(merged_orders, merged_refunds)
            refunds_to_publish = [
                refund for key, refund in merged_refunds.items()
                if key not in existing_refunds or refund.updated_at > existing_refunds[key].updated_at
            ]
            updated_orders = {order.order_id for order in orders_to_publish}
            for refund in refunds_to_publish:
                previous = existing_refunds.get(refund.refund_id)
                if previous and previous.item_id != refund.item_id and refund.order_id not in updated_orders:
                    raise ValidationError(
                        f"Moving refund {refund.refund_id} from {previous.item_id} to {refund.item_id} "
                        f"requires a newer version of order {refund.order_id} in the same batch",
                        entity_type="refund", entity_id=refund.refund_id,
                    )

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

                for refund in refunds_to_publish:
                    cur.execute(
                        """
                        INSERT INTO stg.refunds (
                            refund_id, order_id, item_id, currency, status,
                            amount_cents, refunded_at, updated_at, payload_hash, published_run_id
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (refund_id) DO UPDATE SET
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

                # Every retained line of a revised order was stamped with this
                # run. Prune only after refunds have moved off the retired lines.
                if orders_to_publish:
                    cur.execute(
                        """
                        DELETE FROM stg.order_items i USING stg.orders o
                        WHERE i.order_id = o.order_id AND o.published_run_id = %s
                          AND i.published_run_id <> o.published_run_id
                        """,
                        (run_id,),
                    )

                record_publication(
                    cur, run_id, orders=bool(orders_to_publish), refunds=bool(refunds_to_publish)
                )

                # Autoanalyze cannot see the initial load before commit. Give the
                # mart joins current statistics for this transaction's checks.
                if mode == "full" and orders_to_publish:
                    cur.execute("ANALYZE stg.orders, stg.order_items, stg.refunds")

                # Run 14 SQL quality checks inside the same transaction
                quality_rows = read_quality_checks(cur, quality_sql)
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
                    VALUES (%s, %s, clock_timestamp(), %s)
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
                        orders_published = %s, refunds_published = %s, refunds_pending = %s,
                        finished_at = clock_timestamp()
                    WHERE run_id = %s
                    """,
                    (len(orders_to_publish), len(refunds_to_publish), refunds_pending, run_id),
                )
            conn.commit()
        except Exception as exc:
            source_type, source_id = "batch", stage
            error_code = f"{stage.upper()}_ERROR"
            failed_results = None
            if isinstance(exc, ValidationError):
                if isinstance(exc, PendingRefundMove):
                    error_code = "PENDING_REFUND_MOVE"
                elif isinstance(exc, VersionConflictError):
                    error_code = "VERSION_CONFLICT"
                else:
                    error_code = "VALIDATION_ERROR"
                source_type = exc.entity_type or source_type
                source_id = exc.entity_id or source_id
            elif isinstance(exc, InvalidOrderTimestamp):
                source_type, source_id = "order", exc.order_id
            elif isinstance(exc, SnapshotError):
                error_code = exc.code
                source_type = "order" if exc.order_id else "batch"
                source_id = exc.order_id or "orders.json"
            elif isinstance(exc, QualityContractError):
                source_id = "quality_checks"
                error_code = "QUALITY_CONTRACT_ERROR"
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
                    refunds_pending=refunds_pending,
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
            refunds_pending=refunds_pending,
            window_lower=lower,
            window_upper=upper,
        )


def run_check(
    database_url: str,
    *,
    data_dir: Path | None = None,
    sql_dir: Path = SQL_DIR,
    acceptance: bool = False,
    changes_only: bool = False,
    require_current: bool = False,
    record: bool = False,
) -> dict[str, Any]:
    """Check one committed publication. With no data directory, run SQL checks only."""
    if changes_only and (acceptance or data_dir is None):
        raise ValueError("Changes require source files and cannot prove acceptance")
    if require_current and (changes_only or data_dir is None):
        raise ValueError("Requiring a current snapshot needs both source files")
    quality_sql = (sql_dir / "003_quality_checks.sql").read_text(encoding="utf-8")
    with psycopg.connect(database_url, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            checked_at = cur.execute("SELECT transaction_timestamp() AS ts").fetchone()["ts"]
            publication = _publication(conn)
            upper = publication["window_upper"]
            guard_issue = publication["issue"]
            sql_error = None
            try:
                checks = read_quality_checks(cur, quality_sql)
            except QualityContractError as exc:
                sql_error = f"QUALITY_CONTRACT_ERROR: {exc}"
                checks = []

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

            result = reconcile(
                cur, data_dir, upper, db_totals, acceptance=acceptance,
                changes_only=changes_only, lookback=timedelta(hours=LOOKBACK_HOURS),
            )

    failed_checks = [c for c in checks if not c["passed"]]
    reconciliation_errors = [sql_error] if sql_error else []
    coverage = {"SQL": "FAIL" if sql_error or failed_checks else "PASS"}
    for name, errors in result.sections.items():
        if errors is None:
            coverage[name] = "SKIP"
        else:
            coverage[name] = "FAIL" if errors else "PASS"
            reconciliation_errors.extend(f"{name}: {error}" for error in errors)

    # A manifest describes the whole input, and the acceptance size is a demo
    # constraint. Neither changes the outcome of the checkpoint comparison.
    checkpoint_status = "UNKNOWN"
    snapshot_status = "UNKNOWN"
    if guard_issue:
        coverage["publication"] = "FAIL"
        reconciliation_errors.insert(0, _publication_error(guard_issue))
        checkpoint_status = "FAIL"
        if data_dir is not None and guard_issue.get("source_type"):
            # The guard already proved the staged version invalid. There is
            # no trusted cutoff for the remaining source comparisons.
            result.add_history_issue(HistoryIssue(
                guard_issue["code"], guard_issue["source_type"], guard_issue["source_id"],
                guard_issue["updated_at"], guard_issue["published_run_id"],
            ))
    elif upper is not None:
        coverage["publication"] = "PASS"
    if result.scope == "snapshot" and upper is not None:
        checkpoint_failed = any(
            status == "FAIL" for name, status in coverage.items() if name not in ("manifest.json", "acceptance")
        )
        checkpoint_status = "FAIL" if checkpoint_failed else "PASS"
        if checkpoint_failed or coverage["manifest.json"] == "FAIL" or result.history_status == "FAIL":
            snapshot_status = "DRIFT"
        elif result.history_status != "PASS":
            snapshot_status = "UNKNOWN"
        elif any(source and source["pending"] for source in result.sources.values()):
            snapshot_status = "PENDING"
        else:
            snapshot_status = "CURRENT"

    # History governs replay safety independently of the checkpoint KPIs.
    coverage["history"] = result.history_status
    for issue in result.history_issues:
        if issue.code != "UNVERIFIED_LEGACY":
            reconciliation_errors.append(f"{issue.code}: {issue.message()}")
    if acceptance and result.history_status != "PASS":
        reconciliation_errors.append("Acceptance requires verified publication history")
    if require_current:
        coverage["require_current"] = "PASS" if snapshot_status == "CURRENT" else "FAIL"
        if snapshot_status != "CURRENT":
            reconciliation_errors.append(f"Required CURRENT snapshot, found {snapshot_status}")

    report = {
        "passed": not failed_checks and not reconciliation_errors,
        "checked_at": _ensure_utc(checked_at).isoformat(),
        "scope": result.scope,
        "checkpoint_status": checkpoint_status,
        "snapshot_status": snapshot_status,
        "history_status": result.history_status,
        "history_issues": [asdict(issue) for issue in result.history_issues],
        "history_issue_count": result.history_issue_count,
        "detail_counts": result.detail_counts,
        "history_note": result.history_note,
        "source_counts": result.sources,
        "differences": result.differences,
        "publication_issue": guard_issue,
        "run_id": publication["run_id"],
        "window_upper": _ensure_utc(upper).isoformat() if upper else None,
        "coverage": coverage,
        "checks": checks,
        "failed_checks": failed_checks,
        "db_totals": db_totals,
        "reconciliation_errors": reconciliation_errors,
    }
    if record:
        # Append separately from the read-only snapshot. A concurrent sync may
        # have advanced the checkpoint, so never look up the run a second time.
        try:
            with psycopg.connect(database_url) as audit:
                check_id = audit.execute(
                    """
                    INSERT INTO ops.reconciliation_runs (
                        run_id, window_upper, checked_at, scope, passed, checkpoint_status,
                        snapshot_status, coverage, source_counts
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING check_id
                    """,
                    (report["run_id"], upper, checked_at, result.scope, report["passed"], checkpoint_status,
                     snapshot_status, Jsonb({**coverage, "publication_issue": guard_issue} if guard_issue else coverage),
                     Jsonb(result.sources)),
                ).fetchone()[0]
        except psycopg.Error as exc:
            report["passed"] = False
            reconciliation_errors.append(f"RECORD_ERROR: could not confirm audit write ({exc.sqlstate or 'connection'})")
        else:
            report["check_id"] = check_id
    return report


def get_env_database_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://hub_admin:hub_admin_password@localhost:5432/commerce")


def get_env_api_url() -> str:
    return os.environ.get("API_BASE_URL", "http://localhost:8080")


def get_env_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "data"))
