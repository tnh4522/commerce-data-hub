"""PostgreSQL integration tests against commerce_test (no silent skipping)."""

from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row

from commerce_hub.http_client import OrdersApiClient
from commerce_hub.mock_api import create_server
from commerce_hub.pipeline import PipelineFailureError, init_schema, run_check, run_sync

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"
SCENARIOS_DIR = ROOT_DIR / "scenarios"
DASHBOARD_DIR = ROOT_DIR / "dashboard"
BASE_TIME = datetime(2026, 10, 5, tzinfo=timezone.utc)
NEXT_TIME = datetime(2026, 10, 6, tzinfo=timezone.utc)


def _get_test_db_url() -> str:
    return os.environ.get(
        "TEST_DATABASE_URL",
        "postgresql://hub_admin:hub_admin_password@localhost:5432/commerce_test",
    )


def _reset_test_db(db_url: str) -> None:
    with psycopg.connect(db_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_catalog.current_database()")
            (database_name,) = cur.fetchone()
            if database_name != "commerce_test":
                raise RuntimeError(
                    f"Refusing to reset database {database_name!r}. "
                    "TEST_DATABASE_URL must connect to 'commerce_test'."
                )
            cur.execute("DROP SCHEMA IF EXISTS mart, stg, raw, ops CASCADE;")


class _ApiServerContext:
    def __init__(self, orders_path: Path) -> None:
        self.orders_path = orders_path
        self.server = create_server("127.0.0.1", 0, orders_path)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "_ApiServerContext":
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()


class DatabaseIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db_url = _get_test_db_url()
        _reset_test_db(self.db_url)
        self.tmp_dir = Path(tempfile.mkdtemp())
        shutil.copy(FIXTURES_DIR / "three_orders_orders.json", self.tmp_dir / "orders.json")
        shutil.copy(FIXTURES_DIR / "three_orders_refunds.csv", self.tmp_dir / "refunds.csv")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _published_state(self) -> tuple:
        with psycopg.connect(self.db_url) as conn:
            return conn.execute(
                """
                SELECT (SELECT jsonb_agg(o ORDER BY order_id) FROM stg.orders o),
                       (SELECT jsonb_agg(i ORDER BY item_id) FROM stg.order_items i),
                       (SELECT jsonb_agg(r ORDER BY refund_id) FROM stg.refunds r),
                       (SELECT jsonb_agg(c ORDER BY source_name) FROM ops.checkpoints c)
                """
            ).fetchone()

    def _assert_failed_sync(self, api: _ApiServerContext, code: str, **options) -> None:
        before = self._published_state()
        with self.assertRaisesRegex(PipelineFailureError, code):
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME, **options)
        self.assertEqual(self._published_state(), before)
        with psycopg.connect(self.db_url) as conn:
            latest = conn.execute(
                """
                SELECT r.status, r.finished_at IS NOT NULL, q.error_code
                FROM ops.pipeline_runs r LEFT JOIN ops.quarantine q USING (run_id)
                ORDER BY r.run_id DESC LIMIT 1
                """
            ).fetchone()
            self.assertEqual(latest, ("failed", True, code))

    def test_missing_and_invalid_sources_are_distinct_from_empty_sources(self) -> None:
        orders = self.tmp_dir / "orders.json"
        refunds = self.tmp_dir / "refunds.csv"
        header = refunds.read_text(encoding="utf-8").splitlines()[0]
        with _ApiServerContext(orders) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "orphan_refund.csv")
            refunds.unlink()
            self._assert_failed_sync(api, "EXTRACT_ERROR")
            for invalid in ["", "order_id,refund_id", header + ",status", header + "\nshort,row"]:
                refunds.write_text(invalid, encoding="utf-8")
                self._assert_failed_sync(api, "EXTRACT_ERROR")
            refunds.write_text(header + "\n", encoding="utf-8")

        orders.unlink()
        with _ApiServerContext(orders) as api:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(api.base_url + "/health", timeout=5)
            self.assertEqual(err.exception.code, 503)
            err.exception.close()
            client = OrdersApiClient(api.base_url, max_retries=0)
            with patch("commerce_hub.pipeline.OrdersApiClient", return_value=client):
                self._assert_failed_sync(api, "EXTRACT_ERROR")

        orders.write_text("[]", encoding="utf-8")
        with _ApiServerContext(orders) as api:
            with urllib.request.urlopen(api.base_url + "/health", timeout=5) as response:
                self.assertEqual(json.load(response)["orders"], 0)
            result = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((result.orders_fetched, result.refunds_fetched), (0, 0))
            self.assertEqual(run_check(self.db_url)["db_totals"]["net_sales_cents"], 4200)

    def test_item_id_cannot_be_reused_by_another_order(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        order = json.loads(path.read_text(encoding="utf-8"))[1]
        order["updated_at"] = "2026-10-05T01:00:00Z"
        order["items"][0]["item_id"] = "ITM0000003"
        path.write_text(json.dumps([order]), encoding="utf-8")
        with _ApiServerContext(path) as api:
            self._assert_failed_sync(api, "VALIDATION_ERROR")

    def test_raw_sql_and_publish_failures_recover_without_retagging_raw(self) -> None:
        sql_dir = self.tmp_dir / "sql"
        shutil.copytree(ROOT_DIR / "sql", sql_dir)
        quality = sql_dir / "003_quality_checks.sql"
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            with (self.tmp_dir / "refunds.csv").open("a", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow([
                    "REF_NEW", "ORD000002", "ITM0000002", "USD", "succeeded", "400",
                    "2026-10-03T04:00:00Z", "2026-10-05T02:00:00Z",
                ])
            with psycopg.connect(self.db_url) as conn:
                conn.execute("ALTER TABLE raw.records ADD CONSTRAINT reject_new CHECK (source_id <> 'REF_NEW')")
            self._assert_failed_sync(api, "RAW_ERROR")
            with psycopg.connect(self.db_url) as conn:
                conn.execute("ALTER TABLE raw.records DROP CONSTRAINT reject_new")
            quality.unlink()
            self._assert_failed_sync(api, "READ_SQL_ERROR", sql_dir=sql_dir)
            quality.write_text("SELECT 1 / 0", encoding="utf-8")
            self._assert_failed_sync(api, "PUBLISH_ERROR", sql_dir=sql_dir)
            quality.write_text(
                "SELECT 'sentinel' AS check_name, FALSE AS passed, 1 AS failed_count, 'fail' AS details",
                encoding="utf-8",
            )
            self._assert_failed_sync(api, "QUALITY_CHECK_FAILED", sql_dir=sql_dir)
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((recovered.new_raw_versions, recovered.refunds_published), (0, 1))
            with psycopg.connect(self.db_url) as conn:
                rows = conn.execute(
                    """
                    SELECT q.error_code FROM raw.records r
                    JOIN ops.quarantine q ON q.run_id = r.first_seen_run_id
                    WHERE r.source_id = 'REF_NEW'
                    """
                ).fetchall()
                self.assertEqual(rows, [("READ_SQL_ERROR",)])
            self.assertEqual(run_check(self.db_url)["db_totals"]["net_sales_cents"], 3800)

    def test_advisory_lock_precedes_schema_setup_and_interrupted_run_is_closed(self) -> None:
        entered = threading.Event()
        resume = threading.Event()

        def pause_before_schema(conn, sql_dir):
            entered.set()
            if not resume.wait(timeout=10):
                raise TimeoutError("Writer did not resume")
            init_schema(conn, sql_dir)

        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            with ThreadPoolExecutor(max_workers=1) as pool:
                with patch("commerce_hub.pipeline.init_schema", side_effect=pause_before_schema) as setup:
                    writer = pool.submit(run_sync, self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
                    try:
                        self.assertTrue(entered.wait(timeout=5))
                        with self.assertRaisesRegex(PipelineFailureError, "another writer"):
                            run_sync(self.db_url, api.base_url, self.tmp_dir)
                        setup.assert_called_once()
                    finally:
                        resume.set()
                    self.assertEqual(writer.result(timeout=10).status, "success")

            before = self._published_state()
            with patch("commerce_hub.pipeline._read_refunds_csv", side_effect=KeyboardInterrupt):
                with self.assertRaises(KeyboardInterrupt):
                    run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(self._published_state(), before)
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            with psycopg.connect(self.db_url) as conn:
                runs = conn.execute(
                    """
                    SELECT status, finished_at IS NOT NULL, error_code
                    FROM ops.pipeline_runs LEFT JOIN ops.quarantine USING (run_id) ORDER BY run_id
                    """
                ).fetchall()
                self.assertEqual(
                    runs,
                    [("success", True, None), ("failed", True, "INTERRUPTED"), ("success", True, None)],
                )

    def test_upper_boundary_is_published_on_next_run(self) -> None:
        orders = self.tmp_dir / "orders.json"
        payload = json.loads(orders.read_text(encoding="utf-8"))
        payload[0]["updated_at"] = "2026-10-05T00:00:00Z"
        orders.write_text(json.dumps(payload), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        content = refunds.read_text(encoding="utf-8").replace("2026-10-02T05:05:00Z", "2026-10-05T00:00:00Z")
        refunds.write_text(content, encoding="utf-8")
        with _ApiServerContext(orders) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self.assertEqual((first.orders_published, first.refunds_published), (2, 0))
            second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((second.orders_published, second.refunds_published), (1, 1))
            self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir)["passed"])

    def test_full_lifecycle_idempotency_late_refund_and_failure_isolation(self) -> None:
        t1 = datetime(2026, 10, 5, 0, 0, 0, tzinfo=timezone.utc)
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            # 1. Initial full sync of 3-order fixture
            res1 = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=t1)
            self.assertEqual(res1.status, "success")
            self.assertEqual(res1.orders_fetched, 3)
            self.assertEqual(res1.refunds_fetched, 1)
            self.assertEqual(res1.new_raw_versions, 4)

            check1 = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertTrue(check1["passed"], msg=str(check1))
            self.assertEqual(check1["db_totals"]["paid_orders"], 3)
            self.assertEqual(check1["db_totals"]["total_merchandise_cents"], 4800)
            self.assertEqual(check1["db_totals"]["total_succeeded_refund_cents"], 600)
            self.assertEqual(check1["db_totals"]["net_sales_cents"], 4200)

            # Verify all 6 dashboard SQL queries execute cleanly
            with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    for sql_file in sorted(DASHBOARD_DIR.glob("*.sql")):
                        cur.execute(sql_file.read_text(encoding="utf-8"))
                        rows = cur.fetchall()
                        self.assertGreater(len(rows), 0, msg=f"{sql_file.name} returned 0 rows")

                    # Verify Vietnam timezone split for ORD000002 (2026-09-30T18:00Z -> 2026-10-01 VN)
                    cur.execute(
                        """
                        SELECT event_date_vn::text AS d, SUM(event_net_sales_cents)::BIGINT AS net
                        FROM mart.daily_sales
                        GROUP BY event_date_vn
                        ORDER BY event_date_vn
                        """
                    )
                    by_day = {r["d"]: r["net"] for r in cur.fetchall()}
                    self.assertEqual(by_day, {"2026-09-30": 1800, "2026-10-01": 3000, "2026-10-02": -600})

            # 2. Idempotency rerun
            t2 = datetime(2026, 10, 5, 1, 0, 0, tzinfo=timezone.utc)
            res2 = run_sync(self.db_url, api.base_url, self.tmp_dir, full=False, upper_override=t2)
            self.assertEqual(res2.status, "success")
            self.assertEqual(res2.new_raw_versions, 0)
            self.assertEqual(res2.orders_published, 0)
            self.assertEqual(res2.refunds_published, 0)
            check2 = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual(check2["db_totals"], check1["db_totals"])

            # 3. Late-arriving refund for ORD000002
            with (self.tmp_dir / "refunds.csv").open("a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(
                    ["REF000002", "ORD000002", "ITM0000002", "USD", "succeeded", "400", "2026-10-03T04:00:00Z", "2026-10-05T02:00:00Z"]
                )
            t3 = datetime(2026, 10, 5, 3, 0, 0, tzinfo=timezone.utc)
            res3 = run_sync(self.db_url, api.base_url, self.tmp_dir, full=False, upper_override=t3)
            self.assertEqual(res3.status, "success")
            self.assertEqual(res3.new_raw_versions, 1)
            self.assertEqual(res3.refunds_published, 1)
            check3 = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertTrue(check3["passed"])
            self.assertEqual(check3["db_totals"]["total_succeeded_refund_cents"], 1000)
            self.assertEqual(check3["db_totals"]["net_sales_cents"], 3800)

            # 4. Over-refund failure must rollback and preserve checkpoint & staging
            t4 = datetime(2026, 10, 5, 4, 0, 0, tzinfo=timezone.utc)
            with self.assertRaises(PipelineFailureError):
                run_sync(
                    self.db_url,
                    api.base_url,
                    self.tmp_dir,
                    full=False,
                    upper_override=t4,
                    refunds_csv_path=SCENARIOS_DIR / "over_refund.csv",
                )

            with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT last_successful_upper FROM ops.checkpoints WHERE source_name = 'commerce_hub'")
                    cp = cur.fetchone()["last_successful_upper"]
                    self.assertEqual(cp, t3)
                    cur.execute("SELECT COUNT(*) AS cnt FROM ops.quarantine")
                    self.assertEqual(cur.fetchone()["cnt"], 1)
                    cur.execute("SELECT status FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 1")
                    self.assertEqual(cur.fetchone()["status"], "failed")

            # Verify staged data remained at t3 state
            check_after_fail = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual(check_after_fail["db_totals"], check3["db_totals"])

        # 5. Version conflict against already-staged order
        bad_orders = json.loads((FIXTURES_DIR / "three_orders_orders.json").read_text(encoding="utf-8"))
        bad_orders[0]["channel"] = "marketplace"  # same updated_at, different payload!
        (self.tmp_dir / "orders.json").write_text(json.dumps(bad_orders), encoding="utf-8")
        t5 = datetime(2026, 10, 5, 5, 0, 0, tzinfo=timezone.utc)
        with _ApiServerContext(self.tmp_dir / "orders.json") as bad_api:
            with self.assertRaises(PipelineFailureError) as ctx:
                run_sync(self.db_url, bad_api.base_url, self.tmp_dir, full=True, upper_override=t5)
            self.assertIn("VERSION_CONFLICT", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
