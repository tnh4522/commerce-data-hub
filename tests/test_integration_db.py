"""PostgreSQL integration tests against commerce_test (no silent skipping)."""

from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from commerce_hub.mock_api import create_server
from commerce_hub.pipeline import PipelineFailureError, run_check, run_sync

ROOT_DIR = Path(__file__).resolve().parent.parent
FIXTURES_DIR = ROOT_DIR / "fixtures"
SCENARIOS_DIR = ROOT_DIR / "scenarios"
DASHBOARD_DIR = ROOT_DIR / "dashboard"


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
