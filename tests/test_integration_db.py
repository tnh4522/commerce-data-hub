"""PostgreSQL integration tests against commerce_test (no silent skipping)."""

from __future__ import annotations

import csv
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from unittest.mock import patch

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from commerce_hub.__main__ import main
from commerce_hub.core import VN_TZ, canonical_payload_hash, read_refunds_csv
from commerce_hub.generate import build_manifest, generate_dataset
from commerce_hub.http_client import OrdersApiClient
from commerce_hub.mock_api import create_server
from commerce_hub.pipeline import PipelineFailureError, init_schema, run_check, run_sync
from commerce_hub.quality import QUALITY_CHECKS_V1
from dashboard.provision import cards
from tests.reader_access import reader_url, verify_reader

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

    def _check_cli(self, *flags: str, data_dir: Path | None = None) -> tuple[int, str]:
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["check", "--database-url", self.db_url, "--data-dir", str(data_dir or self.tmp_dir), *flags])
        return code, output.getvalue()

    def test_dashboard_reader_filters_and_last_publication(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            published = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "over_refund.csv")

        verify_reader(self.db_url)
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["check", "--database-url", reader_url(self.db_url), "--sql-only", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("hub_checker", json.loads(output.getvalue())["error"])
        self.assertNotIn("password", output.getvalue())
        with psycopg.connect(reader_url(self.db_url)) as reader:
            # Bind the same template variables that Metabase supplies to each dashboard card.
            definitions = list(cards())
            self.assertEqual(len(definitions), 14)

            def results(channel="all", start="2026-09-01", end="2026-11-30"):
                values = {"channel": channel, "date_from": start, "date_to": end}
                output = {}
                for _, title, sql, *_ in definitions:
                    for key in values:
                        sql = sql.replace("{{" + key + "}}", f"%({key})s")
                    output[title] = reader.execute(sql, values).fetchall()
                return output

            all_channels = results()
            self.assertEqual(all_channels["Net sales"], [(42,)])
            self.assertEqual(all_channels["Merchandise"], [(48,)])
            self.assertEqual(all_channels["Refunds"], [(6,)])
            latest = all_channels["Latest sync and current publication"]
            self.assertEqual(latest[0][1], f"{published.run_id + 1} · failed")
            self.assertEqual(latest[0][3], f"{published.run_id} · 14/14 passed")
            self.assertEqual(latest[0][5], "Not recorded")
            self.assertEqual(latest[1][1:4], ("Not run", "Cutoff (UTC+7)", "2026-10-05 07:00:00"))
            self.assertIsNotNone(latest[2][3])
            self.assertEqual(latest[3][1], "1")
            self.assertEqual(latest[4][5], "? / ?")
            self.assertEqual((latest[4][1], latest[5][1]), ("0 / 0", "0 / 1"))
            start_vn = published.window_lower.astimezone(VN_TZ).strftime("%Y-%m-%d %H:%M:%S")
            self.assertEqual((latest[5][3], latest[5][5]), (start_vn, "Unknown"))
            failed, initial = all_channels["Sync history"]
            self.assertEqual(failed[-1], "VALIDATION_ERROR")
            self.assertEqual(failed[4:6], ("0 / 0", "1 / 0"))
            self.assertEqual(initial[4:6], ("3 / 3", "1 / 1"))
            self.assertEqual(initial[7:9], (start_vn, "2026-10-05 07:00:00"))
            differences = all_channels["Staging minus marts (orders and USD cents)"]
            self.assertEqual(len(differences), 3)
            for _, orders, merchandise, refunds, net in differences:
                self.assertIn(orders, (None, 0))
                self.assertEqual((merchandise, refunds, net), (0, 0, 0))

            for channel, net, count in [("web", 22, 2), ("marketplace", 20, 1)]:
                with self.subTest(channel=channel):
                    filtered = results(channel)
                    self.assertEqual(filtered["Net sales"], [(net,)])
                    self.assertEqual(filtered["Net sales by channel (USD)"], [(channel, net)])
                    self.assertEqual(filtered["Cohort orders"], [(count,)])
                    self.assertEqual(sum(row[-1] for row in filtered["Products by original paid date (USD)"]), net)

            refund_day = results(start="2026-10-02", end="2026-10-02")
            self.assertEqual(refund_day["Net sales"], [(-6,)])
            self.assertEqual(refund_day["Paid orders"], [(0,)])
            paid_day = results(start="2026-09-30", end="2026-09-30")
            self.assertEqual(paid_day["AOV after refunds"], [(12,)])
            empty = results(start="2026-09-01", end="2026-09-01")
            for name in ("AOV before refunds", "AOV after refunds", "Orders refunded"):
                self.assertEqual(empty[name], [])
            self.assertEqual(empty["Daily net sales by channel (USD)"], [])
            self.assertEqual(empty["Products by original paid date (USD)"], [])

    def test_reader_upgrade_revokes_legacy_grants_and_future_tables(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "over_refund.csv")
        state = self._published_state()
        ddl = (ROOT_DIR / "sql/007_dashboard_access.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                GRANT USAGE ON SCHEMA stg, mart, ops TO hub_reader;
                GRANT SELECT ON ALL TABLES IN SCHEMA stg, mart, ops TO hub_reader;
                ALTER DEFAULT PRIVILEGES IN SCHEMA stg, mart, ops GRANT SELECT ON TABLES TO hub_reader;
                UPDATE ops.quarantine SET error_code='private-marker', raw_payload='{"private-marker": 1}';
                UPDATE ops.pipeline_runs SET error_message='private-marker' WHERE status='failed';
                CREATE TABLE mart.legacy_probe (value text)
            """)
            conn.commit()
            grants = """SELECT has_column_privilege('hub_reader','stg.orders','customer_id','SELECT'),
                               has_column_privilege('hub_reader','ops.quarantine','raw_payload','SELECT'),
                               has_table_privilege('hub_reader','mart.legacy_probe','SELECT')"""
            conn.execute(ddl)
            self.assertEqual(conn.execute(grants).fetchone(), (False,) * 3)
            conn.rollback()
            self.assertEqual(conn.execute(grants).fetchone(), (True,) * 3)
            for _ in range(2):
                init_schema(conn)
                self.assertEqual(conn.execute(grants).fetchone(), (False,) * 3)
            for schema in ("mart", "ops", "stg"):
                conn.execute(f"CREATE TABLE {schema}.future_probe (value text)")
                self.assertFalse(conn.execute(
                    "SELECT has_table_privilege('hub_reader', %s, 'SELECT')", (f"{schema}.future_probe",)
                ).fetchone()[0])
        verify_reader(self.db_url)
        with psycopg.connect(reader_url(self.db_url), row_factory=dict_row) as reader:
            row = reader.execute("SELECT * FROM mart.bi_operations ORDER BY run_id DESC").fetchone()
            self.assertEqual(row["error_code"], "OTHER")
            self.assertNotIn("private-marker", str(row))
            self.assertNotIn("error_message", row)
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                reader.execute("SELECT * FROM mart.future_probe")
        self.assertEqual(self._published_state(), state)
        self.assertEqual(run_check(self.db_url)["db_totals"]["net_sales_cents"], 4200)

    def test_operations_matches_the_checked_run_even_when_cutoff_is_reused(self) -> None:
        sql = (DASHBOARD_DIR / "05_data_operations_runs.sql").read_text(encoding="utf-8")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            run_check(self.db_url, data_dir=self.tmp_dir, record=True)
            path = self.tmp_dir / "refunds.csv"
            with path.open("a", encoding="utf-8") as out:
                out.write("WAIT,ORD000001,ITM0000001,USD,succeeded,100,2026-10-02T05:00:00Z,2026-10-05T00:00:00Z\n")
            second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
                row = conn.execute(sql).fetchone()
                self.assertEqual(row["published_run_id"], second.run_id)
                self.assertEqual(row["published_upper"], BASE_TIME)
                self.assertGreaterEqual(row["age_seconds"], 0)
                self.assertEqual(row["pending_at_sync"], 1)
                self.assertIsNone(row["check_id"])
                self.assertIsNone(row["pending_orders"])
                conn.commit()
                # One additional row arrives after sync. The audit must not rewrite the sync count.
                with path.open("a", encoding="utf-8") as out:
                    out.write("WAIT2,ORD000001,ITM0000001,USD,succeeded,100,2026-10-02T05:00:00Z,2026-10-05T01:00:00Z\n")
                verified = run_check(self.db_url, data_dir=self.tmp_dir, record=True)
                self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "over_refund.csv")
                row = conn.execute(sql).fetchone()
                self.assertEqual((row["status"], row["check_result"]), ("failed", "Not run"))
                self.assertEqual(row["check_id"], verified["check_id"])
                self.assertEqual(row["checked_at"], datetime.fromisoformat(verified["checked_at"]))
                self.assertEqual((row["checkpoint_status"], row["snapshot_status"]), ("PASS", "PENDING"))
                self.assertEqual((row["pending_at_sync"], row["pending_orders"], row["pending_refunds"]), (1, "0", "2"))
                self.assertEqual(row["history_status"], "PASS")
                panel_sql = next(query for _, title, query, *_ in cards() if title == "Latest sync and current publication")
                waiting = conn.execute(panel_sql).fetchall()[4]
                self.assertEqual((waiting["Current data"], waiting["Last check"]), ("1", "0 / 2"))
                conn.execute("DELETE FROM ops.quality_results WHERE run_id = %s AND check_name = 'orders_have_items'",
                             (second.run_id,))
                self.assertEqual(conn.execute(sql).fetchone()["published_checks"], "Incomplete")
                conn.rollback()

    def test_acceptance_requires_complete_10000_order_snapshot(self) -> None:
        snapshot = self.tmp_dir / "generated"
        manifest = generate_dataset(snapshot, num_orders=10_000, seed=20261213)
        with _ApiServerContext(snapshot / "orders.json") as api:
            result = run_sync(
                self.db_url, api.base_url, snapshot,
                upper_override=datetime(2026, 12, 14, tzinfo=timezone.utc),
            )
        self.assertEqual(result.orders_published, 10_000)
        with psycopg.connect(self.db_url) as conn:
            analyzed = conn.execute(
                "SELECT DISTINCT tablename FROM pg_stats WHERE schemaname = 'stg' AND attname = 'order_id'"
            ).fetchall()
            self.assertEqual({name for (name,) in analyzed}, {"orders", "order_items", "refunds"})
        code, output = self._check_cli("--acceptance", data_dir=snapshot)
        self.assertEqual(code, 0, output[:3000])
        self.assertIn(f"Published run_id={result.run_id}", output)
        self.assertNotIn("[SKIP]", output)
        code, output_json = self._check_cli("--acceptance", "--require-current", "--json", data_dir=snapshot)
        self.assertEqual(code, 0, output_json[:3000])
        checked = json.loads(output_json)
        self.assertEqual(checked["history_status"], "PASS")
        self.assertEqual(checked["db_totals"]["net_sales_cents"], manifest["net_sales_cents"])
        for name in (
            "SQL", "manifest.json", "orders.json", "refunds.csv", "reference totals",
            "mart.daily_sales", "mart.daily_order_cohorts", "mart.product_sales",
        ):
            self.assertIn(f"[PASS] {name}", output)

        # An identical 10,001st row used to pass every check after grouping by ID.
        orders_path = snapshot / "orders.json"
        original_orders = orders_path.read_bytes()
        orders = json.loads(original_orders)
        orders_path.write_text(json.dumps(orders + [orders[0]]), encoding="utf-8")
        strict = ("--acceptance", "--require-current", "--json")
        code, output = self._check_cli(*strict, "--record", data_dir=snapshot)
        report = json.loads(output)
        self.assertEqual(code, 1, report["snapshot_status"])
        self.assertEqual(report["snapshot_status"], "DRIFT")
        self.assertEqual(report["coverage"]["orders.json"], "FAIL")
        self.assertEqual(report["coverage"]["SQL"], "PASS")
        self.assertEqual(len(report["checks"]), 14)
        counts = report["source_counts"]["orders"]
        self.assertEqual((counts["rows"], counts["distinct_ids"]), (10001, 10000))
        self.assertEqual((counts["error_code"], counts["order_id"]), ("DUPLICATE_ORDER_ID", "ORD000001"))
        with psycopg.connect(self.db_url) as conn:
            audit = conn.execute(
                """SELECT run_id, scope, passed, snapshot_status, source_counts->'orders'
                   FROM ops.reconciliation_runs WHERE check_id = %s""", (report["check_id"],)
            ).fetchone()
            self.assertEqual(audit, (result.run_id, "snapshot", False, "DRIFT", counts))
        orders_path.write_bytes(original_orders)
        code, output = self._check_cli(*strict, data_dir=snapshot)
        self.assertEqual(code, 0, output[:3000])
        restored = json.loads(output)
        self.assertEqual(restored["run_id"], result.run_id)
        counts = restored["source_counts"]["orders"]
        self.assertEqual((counts["rows"], counts["distinct_ids"]), (10000, 10000))
        self.assertEqual(restored["db_totals"]["net_sales_cents"], 86270000)
        self.assertEqual(restored["snapshot_status"], "CURRENT")

        # Each missing file must fail acceptance even if the other two are valid.
        for name in ("manifest.json", "orders.json", "refunds.csv"):
            with self.subTest(missing=name):
                path = snapshot / name
                saved = path.rename(self.tmp_dir / "saved")
                try:
                    code, output = self._check_cli("--acceptance", data_dir=snapshot)
                    self.assertEqual(code, 1)
                    self.assertIn(f"{name}: Required file missing", output)
                finally:
                    saved.rename(path)

        # B2: the latest version and regenerated manifest still match to the cent.
        path = snapshot / "refunds.csv"
        original = path.read_text(encoding="utf-8")
        row = original.splitlines()[1]
        self.assertTrue(row.startswith("REF000001,"))
        newer = original.replace(row, row.rsplit(",", 1)[0] + ",2026-12-13T03:00:00Z")
        path.write_text(newer, encoding="utf-8")
        with _ApiServerContext(snapshot / "orders.json") as api:
            second = run_sync(self.db_url, api.base_url, snapshot, upper_override=result.window_upper)
        path.write_text(newer + row.replace(",7600,", ",7601,") + "\n", encoding="utf-8")
        with path.open(encoding="utf-8") as fh:
            regenerated = build_manifest(json.loads((snapshot / "orders.json").read_text(encoding="utf-8")),
                                         list(csv.DictReader(fh)))
        (snapshot / "manifest.json").write_text(json.dumps(regenerated), encoding="utf-8")
        code, output = self._check_cli("--acceptance", "--json", "--record", data_dir=snapshot)
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["run_id"], second.run_id)
        self.assertEqual(report["coverage"]["manifest.json"], "PASS")
        self.assertEqual(report["db_totals"]["net_sales_cents"], 86270000)
        self.assertEqual(report["history_issues"][0]["published_run_id"], result.run_id)
        self.assertIsNone(report["publication_issue"])
        self.assertEqual(report["history_issues"][0]["updated_at"], "2026-09-11T14:20:26+00:00")
        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                """SELECT run_id, passed, checkpoint_status, snapshot_status, coverage->>'history'
                   FROM ops.reconciliation_runs WHERE check_id = %s""", (report["check_id"],)
            ).fetchone(), (second.run_id, False, "PASS", "DRIFT", "FAIL"))
        path.write_text(newer, encoding="utf-8")

        del manifest["paid_order_count"]
        manifest["refund_row_count"] += 1
        manifest["net_sales_cents"] = None
        (snapshot / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        code, output = self._check_cli("--acceptance", data_dir=snapshot)
        self.assertEqual(code, 1)
        for field in ("paid_order_count", "refund_row_count", "net_sales_cents"):
            self.assertIn(f"manifest.json: {field}", output)

        code, output = self._check_cli("--sql-only", data_dir=snapshot)
        self.assertEqual(code, 0, output)
        self.assertIn("[PASS] SQL", output)
        self.assertIn("[SKIP] manifest.json", output)
        self.assertIn("[SKIP] mart.daily_sales", output)

    def test_reconciliation_detects_channel_shift_despite_equal_totals(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        original = run_check(self.db_url)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE stg.orders SET channel = 'marketplace' WHERE order_id = 'ORD000002'")
        check = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(check["db_totals"], original["db_totals"])
        self.assertEqual(check["coverage"]["SQL"], "PASS")
        self.assertEqual(check["coverage"]["reference totals"], "PASS")
        self.assertFalse(check["passed"])
        for name in ("mart.daily_sales", "mart.daily_order_cohorts", "mart.product_sales"):
            self.assertEqual(check["coverage"][name], "FAIL")
        errors = "\n".join(check["reconciliation_errors"])
        self.assertIn("('2026-10-01', 'marketplace', 'USD') merchandise_sales_cents expected=2000 db=3000", errors)
        self.assertIn("('2026-10-01', 'web', 'USD', 'SKU-002') missing database key", errors)
        self.assertIn("('2026-10-01', 'marketplace', 'USD', 'SKU-002') unexpected database key", errors)
        self.assertEqual(self._check_cli()[0], 1)

    def test_refund_date_shift_only_changes_the_event_day(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE stg.refunds SET refunded_at = '2026-10-01T05:00:00Z'")
        check = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertFalse(check["passed"])
        self.assertEqual(check["db_totals"]["net_sales_cents"], 4200)
        self.assertEqual(check["coverage"]["mart.daily_sales"], "FAIL")
        self.assertEqual(check["coverage"]["mart.daily_order_cohorts"], "PASS")
        self.assertEqual(check["coverage"]["mart.product_sales"], "PASS")
        self.assertIn(
            "mart.daily_sales: ('2026-10-01', 'web', 'USD') refunds_cents expected=0 db=600",
            check["reconciliation_errors"],
        )

    def test_zero_value_duplicates_fail_sql_check_and_publication(self) -> None:
        # Preserve all measures and isolate each grain. sync recreates the views
        # at startup, so install the faulty definition through its SQL directory.
        sql_dir = self.tmp_dir / "sql"
        shutil.copytree(ROOT_DIR / "sql", sql_dir)
        marts = sql_dir / "002_marts.sql"
        original = marts.read_text(encoding="utf-8")
        duplicates = {
            "daily_order_cohorts": "0, 0, 0, 0, 0, 0, 0, 0",
            "product_sales": "sku, product_name, 0, 0, 0, 0, 0",
        }
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            for view, fields in duplicates.items():
                with self.subTest(view=view):
                    marts.write_text(original + f"""
                        ALTER VIEW mart.{view} RENAME TO clean_{view};
                        CREATE VIEW mart.{view} AS
                        SELECT * FROM mart.clean_{view} UNION ALL
                        SELECT paid_date_vn, channel, currency, {fields} FROM mart.clean_{view};
                    """, encoding="utf-8")
                    self._assert_failed_sync(api, "QUALITY_CHECK_FAILED", sql_dir=sql_dir)
                    code, output = self._check_cli("--sql-only", "--json")
                    report = json.loads(output)
                    self.assertEqual(code, 1)
                    self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
                    failed, = report["failed_checks"]
                    self.assertEqual((failed["check_name"], failed["failed_count"]), ("no_duplicate_keys", 3))
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertTrue(run_check(self.db_url)["passed"])

    def test_operations_validates_saved_check_evidence_for_each_run(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        sql = (DASHBOARD_DIR / "05_data_operations_runs.sql").read_text(encoding="utf-8")
        cases = [
            ("DELETE FROM ops.quality_results", "No evidence"),
            ("DELETE FROM ops.quality_results WHERE check_name='orders_have_items'", "Incomplete"),
            ("UPDATE ops.quality_results SET check_name='unknown' WHERE check_name='orders_have_items'", "Incomplete"),
            ("UPDATE ops.quality_results SET check_name='no_duplicate_keys' WHERE check_name='orders_have_items'",
             "Incomplete"),
            ("""INSERT INTO ops.quality_results (run_id, check_name, passed, failed_count, details)
                SELECT run_id, check_name, passed, failed_count, details FROM ops.quality_results LIMIT 1""",
             "Incomplete"),
            ("UPDATE ops.quality_results SET passed=false, failed_count=1 WHERE check_name='orders_have_items'",
             "Failed"),
            ("UPDATE ops.quality_results SET failed_count=1 WHERE check_name='orders_have_items'", "Incomplete"),
            ("UPDATE ops.quality_results SET details=NULL WHERE check_name='orders_have_items'", "Incomplete"),
        ]
        with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
            self.assertEqual(conn.execute(sql).fetchone()["published_checks"], "14/14 passed")
            for statement, expected in cases:
                with self.subTest(statement=statement), conn.transaction(force_rollback=True):
                    conn.execute(statement)
                    row = conn.execute(sql).fetchone()
                    self.assertEqual((row["check_result"], row["published_checks"]), (expected, expected))
            names = conn.execute("SELECT check_name FROM ops.quality_checks_v1").fetchall()
            self.assertCountEqual([row["check_name"] for row in names], QUALITY_CHECKS_V1)

    def test_product_labels_must_match_source_staging_and_report(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE stg.order_items SET product_name='WRONG' WHERE item_id='ITM0000001'")
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
        self.assertFalse(report["passed"])
        self.assertEqual(report["snapshot_status"], "DRIFT")
        self.assertEqual(report["coverage"]["stg.order_items"], "FAIL")
        self.assertEqual(report["coverage"]["mart.product_sales"], "FAIL")
        errors = "\n".join(report["reconciliation_errors"])
        for value in ("ITM0000001", "SKU-001", "product_name"):
            self.assertIn(value, errors)
        self.assertNotIn("WRONG", errors)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                UPDATE stg.order_items SET product_name='Wireless Mechanical Keyboard' WHERE item_id='ITM0000001';
                ALTER VIEW mart.product_sales RENAME TO original_products;
                CREATE VIEW mart.product_sales AS
                SELECT paid_date_vn, channel, currency, sku, 'WRONG'::text AS product_name, units_sold,
                       order_count, merchandise_sales_cents, known_refunds_cents, cohort_net_sales_cents
                FROM mart.original_products
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["coverage"]["stg.order_items"], "PASS")
        self.assertEqual(report["coverage"]["mart.product_sales"], "FAIL")
        self.assertEqual([c["check_name"] for c in report["failed_checks"]], ["mart_product_sales_reconciles"])

    def test_cohort_display_rounding_and_duplicate_keys(self) -> None:
        path = self.tmp_dir / "orders.json"
        orders = json.loads(path.read_text(encoding="utf-8"))
        # 2801 cents over two marketplace orders gives a half-cent tie at USD 14.005.
        orders[1]["channel"] = "marketplace"
        orders[1]["items"][0]["unit_price_cents"] = 801
        orders[1]["total_cents"] = 801
        path.write_text(json.dumps(orders), encoding="utf-8")
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir)["passed"])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                ALTER VIEW mart.daily_order_cohorts RENAME TO original_cohorts;
                CREATE VIEW mart.daily_order_cohorts AS
                SELECT paid_date_vn, channel, currency, paid_orders, refunded_orders,
                       merchandise_sales_cents, known_refunds_cents, cohort_net_sales_cents,
                       trunc(pre_refund_aov_cents) AS pre_refund_aov_cents,
                       post_refund_aov_cents, refunded_order_rate + 0.0001 AS refunded_order_rate
                FROM mart.original_cohorts;
                ALTER VIEW mart.product_sales RENAME TO original_products;
                CREATE VIEW mart.product_sales AS
                SELECT * FROM mart.original_products UNION ALL SELECT * FROM mart.original_products
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        errors = "\n".join(report["reconciliation_errors"])
        self.assertIn("pre_refund_aov_usd expected=14.01 db=14.00", errors)
        self.assertIn("refunded_order_rate_pct expected=100.00 db=100.01", errors)
        self.assertIn("duplicate database key", errors)

    def test_check_rejects_changed_source_versions_even_if_kpis_match(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[0]["customer_id"] = "CUST_CHANGED"
        path.write_text(json.dumps(orders), encoding="utf-8")
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertFalse(report["passed"])
        self.assertEqual(report["coverage"]["orders.json"], "FAIL")
        self.assertEqual(report["coverage"]["reference totals"], "PASS")
        self.assertIn("ORD000001", report["reconciliation_errors"][0])

    def _published_state(self) -> tuple:
        with psycopg.connect(self.db_url) as conn:
            return conn.execute(
                """
                SELECT (SELECT jsonb_agg(o ORDER BY order_id) FROM stg.orders o),
                       (SELECT jsonb_agg(i ORDER BY item_id) FROM stg.order_items i),
                       (SELECT jsonb_agg(r ORDER BY refund_id) FROM stg.refunds r),
                       (SELECT jsonb_agg(c ORDER BY source_name) FROM ops.checkpoints c),
                       (SELECT jsonb_agg(a ORDER BY source_type, source_id, source_updated_at)
                        FROM raw.accepted_versions a),
                       (SELECT jsonb_agg(o ORDER BY item_id) FROM raw.item_owners o)
                """
            ).fetchone()

    def _assert_failed_sync(self, api: _ApiServerContext, code: str, **options) -> None:
        before = self._published_state()
        options.setdefault("upper_override", NEXT_TIME)
        with self.assertRaisesRegex(PipelineFailureError, code):
            run_sync(self.db_url, api.base_url, self.tmp_dir, **options)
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

    def _assert_invalid_publication(self, reason: str, oid: str | None = None) -> None:
        before = self._published_state()
        code, output = self._check_cli("--require-current", "--record", "--json")
        report = json.loads(output)
        self.assertEqual(code, 1)
        self.assertEqual((report["run_id"], report["window_upper"]), (None, None))
        self.assertEqual((report["checkpoint_status"], report["snapshot_status"]), ("FAIL", "UNKNOWN"))
        self.assertEqual(report["coverage"]["SQL"], "PASS")
        self.assertEqual(report["coverage"]["publication"], "FAIL")
        self.assertEqual(report["publication_issue"]["code"], reason)
        with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
            audit = conn.execute(
                "SELECT * FROM ops.reconciliation_runs WHERE check_id=%s", (report["check_id"],)
            ).fetchone()
            self.assertIsNone(audit["run_id"])
            self.assertEqual(audit["coverage"]["publication_issue"], report["publication_issue"])
            row = conn.execute((DASHBOARD_DIR / "05_data_operations_runs.sql").read_text(encoding="utf-8")).fetchone()
            self.assertEqual(row["publication_error"], reason)
            for key in ("published_run_id", "published_upper", "check_id", "snapshot_status"):
                self.assertIsNone(row[key])
            failure = conn.execute(
                """SELECT * FROM ops.quarantine JOIN ops.pipeline_runs USING (run_id)
                   ORDER BY run_id DESC LIMIT 1"""
            ).fetchone()
            self.assertEqual(failure["window_lower"], failure["window_upper"])
            self.assertIn(reason, failure["error_message"])
            if oid:
                self.assertEqual(failure["source_id"], oid)
                self.assertEqual(report["publication_issue"]["source_id"], oid)
                self.assertIn("published_upper", report["publication_issue"])
        self.assertEqual(self._published_state(), before)

    def test_checkpoint_must_reference_latest_success_even_at_same_cutoff(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "over_refund.csv")
            self.assertEqual(run_check(self.db_url)["run_id"], second.run_id)
            for run_id, reason in ((first.run_id, "STALE_RUN"), (second.run_id + 1, "INVALID_RUN"),
                                   (None, "INVALID_RUN")):
                with psycopg.connect(self.db_url) as conn:
                    conn.execute("UPDATE ops.checkpoints SET run_id = %s", (run_id,))
                self._assert_failed_sync(api, "PUBLICATION_ERROR")
                self._assert_invalid_publication(reason)
            with psycopg.connect(self.db_url) as conn:
                conn.execute("DELETE FROM ops.checkpoints")
            self._assert_failed_sync(api, "PUBLICATION_ERROR", full=True)
            self._assert_invalid_publication("MISSING_CHECKPOINT")

    def test_guard_upgrade_rollback_and_empty_retry(self) -> None:
        with psycopg.connect(self.db_url) as conn:
            init_schema(conn)
            self.assertEqual(conn.execute("SELECT * FROM ops.publication_guard").fetchone(), (None, None, None))
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_failed_sync(api, "VALIDATION_ERROR", refunds_csv_path=SCENARIOS_DIR / "over_refund.csv")
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        self.assertEqual(first.orders_published, 3)
        before = self._published_state()
        # Simulate the preceding release on a populated test database.
        ddl = (ROOT_DIR / "sql/006_publication_guard.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.db_url) as conn:
            conn.execute("DROP VIEW mart.bi_operations")
            conn.execute("DROP VIEW ops.publication_guard")
            conn.commit()
            conn.execute(ddl)
            conn.rollback()
            report = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertFalse(report["passed"])
            self.assertEqual(report["publication_issue"]["code"], "GUARD_UNAVAILABLE")
            self.assertIsNone(conn.execute("SELECT to_regclass('ops.publication_guard')").fetchone()[0])
            conn.execute(ddl)
            conn.execute(ddl)
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertTrue(report["passed"], report["reconciliation_errors"])
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
        self.assertEqual(before, self._published_state())

    def test_checkpoint_skew_blocks_skipped_correction_until_restored(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        good = self._published_state()
        run_check(self.db_url, data_dir=self.tmp_dir, record=True)
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[1].update(total_cents=1100, updated_at=NEXT_TIME.isoformat())
        orders[1]["items"][0]["unit_price_cents"] = 1100
        path.write_text(json.dumps(orders), encoding="utf-8")
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE ops.checkpoints SET last_successful_upper = %s", (BASE_TIME.replace(day=9),))
        cutoff = BASE_TIME.replace(day=10)
        with _ApiServerContext(path) as api:
            for full in (False, True):
                with patch.object(OrdersApiClient, "fetch_orders") as fetch:
                    self._assert_failed_sync(api, "PUBLICATION_ERROR", full=full, upper_override=cutoff)
                    fetch.assert_not_called()
            self._assert_invalid_publication("CUTOFF_MISMATCH")
            with psycopg.connect(self.db_url) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM raw.records").fetchone(), (4,))
                conn.execute("UPDATE ops.checkpoints SET last_successful_upper = %s", (first.window_upper,))
            self.assertEqual(self._published_state(), good)
            fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=cutoff)
            self.assertEqual((fixed.orders_published, fixed.new_raw_versions), (1, 1))
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=cutoff)
            self.assertEqual((replay.orders_published, replay.new_raw_versions), (0, 0))
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertTrue(report["passed"], report["reconciliation_errors"])
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4300)

    def test_staging_time_and_hash_must_match_the_publishing_run(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            for table, key, oid in (("orders", "order_id", "ORD000002"), ("refunds", "refund_id", "REF000001")):
                with psycopg.connect(self.db_url) as conn:
                    original = conn.execute(
                        f"SELECT updated_at, payload_hash FROM stg.{table} WHERE {key}=%s", (oid,)
                    ).fetchone()
                for stamp, digest, reason in (
                    (BASE_TIME.replace(day=30), original[1], "STAGING_CUTOFF"),
                    (BASE_TIME, original[1], "STAGING_CUTOFF"),
                    (BASE_TIME.replace(day=4), original[1], "STAGING_TIMESTAMP"),
                    (original[0], "changed", "STAGING_HASH"),
                ):
                    with self.subTest(table=table, reason=reason, stamp=stamp):
                        update = f"UPDATE stg.{table} SET updated_at=%s, payload_hash=%s WHERE {key}=%s"
                        with psycopg.connect(self.db_url) as conn:
                            conn.execute(update, (stamp, digest, oid))
                        self.assertFalse(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])
                        for full in (False, True):
                            self._assert_failed_sync(api, "PUBLICATION_ERROR", full=full)
                        self._assert_invalid_publication(reason, oid)
                        with psycopg.connect(self.db_url) as conn:
                            conn.execute(update, (*original, oid))

        # After restoring the known good timestamps, full replay can see the newer correction.
        path = self.tmp_dir / "orders.json"
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[1].update(total_cents=1100, updated_at="2026-10-05T04:00:00Z")
        orders[1]["items"][0]["unit_price_cents"] = 1100
        path.write_text(json.dumps(orders), encoding="utf-8")
        with _ApiServerContext(path) as api:
            fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
        self.assertEqual((fixed.orders_published, fixed.new_raw_versions), (1, 1))
        self.assertEqual((replay.orders_published, replay.new_raw_versions), (0, 0))
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertTrue(report["passed"], report["reconciliation_errors"])
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4300)

    def test_stale_staging_replay_and_missing_accepted_version_are_blocked(self) -> None:
        refunds = self.tmp_dir / "refunds.csv"
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            refunds.write_text(refunds.read_text(encoding="utf-8").replace("05:05:00Z", "05:06:00Z"),
                               encoding="utf-8")
            second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(second.refunds_published, 1)
            with psycopg.connect(self.db_url) as conn:
                conn.execute("""
                    UPDATE stg.refunds SET (updated_at, payload_hash, published_run_id) =
                      (SELECT source_updated_at, payload_hash, published_run_id FROM raw.accepted_versions
                       WHERE source_type='refund' AND published_run_id=%s)
                """, (first.run_id,))
            self._assert_failed_sync(api, "PUBLICATION_ERROR")
            self._assert_invalid_publication("STAGING_RUN", "REF000001")
            with psycopg.connect(self.db_url) as conn:
                conn.execute("DELETE FROM raw.accepted_versions WHERE source_type='refund'")
            self._assert_failed_sync(api, "PUBLICATION_ERROR")
            self._assert_invalid_publication("MISSING_VERSION", "REF000001")

    def test_reject_regressed_window_even_on_full_sync(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            for full in (False, True):
                with self.subTest(full=full), patch.object(OrdersApiClient, "fetch_orders") as fetch:
                    self._assert_failed_sync(api, "WINDOW_ERROR", full=full, upper_override=BASE_TIME)
                    fetch.assert_not_called()
                    with psycopg.connect(self.db_url) as conn:
                        message, = conn.execute(
                            "SELECT error_message FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 1"
                        ).fetchone()
                    self.assertIn(BASE_TIME.isoformat(), message)
                    self.assertIn(NEXT_TIME.isoformat(), message)
            same = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((same.new_raw_versions, same.window_upper), (0, NEXT_TIME))

    def test_invalid_api_response_and_payment_do_not_reach_marts(self) -> None:
        path = self.tmp_dir / "orders.json"
        order = json.loads(path.read_text(encoding="utf-8"))[2]
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            order["updated_at"] = NEXT_TIME.isoformat()
            for page in ({"orders": [order], "next_cursor": None}, {"orders": []}):
                with patch.object(OrdersApiClient, "_get_json", return_value=page):
                    self._assert_failed_sync(api, "EXTRACT_ERROR")
            order.update(updated_at=BASE_TIME.isoformat(), paid_at="2026-11-01T00:00:00Z")
            with patch.object(OrdersApiClient, "_get_json", return_value={"orders": [order], "next_cursor": None}):
                self._assert_failed_sync(api, "VALIDATION_ERROR")
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(recovered.new_raw_versions, 0)
        self.assertEqual(run_check(self.db_url)["db_totals"]["net_sales_cents"], 4200)

        # Older installations may already contain a payment after its update.
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE stg.orders SET paid_at = '2026-11-01T00:00:00Z' WHERE order_id = 'ORD000003'")
        code, output = self._check_cli("--sql-only")
        self.assertEqual(code, 1)
        self.assertIn("[FAIL] orders_timestamp_order (failed_count=1)", output)

    def test_malformed_quality_results_fail_both_sync_and_check(self) -> None:
        sql_dir = self.tmp_dir / "sql"
        shutil.copytree(ROOT_DIR / "sql", sql_dir)
        quality = sql_dir / "003_quality_checks.sql"
        original = quality.read_text(encoding="utf-8").strip().removesuffix(";")
        bad_queries = {
            "empty": "SELECT * FROM checks WHERE FALSE",
            "missing": "SELECT * FROM checks LIMIT 13",
            "duplicate": "SELECT 'orders_have_items' AS check_name, passed, failed_count, details FROM checks",
            "unknown": "SELECT check_name || '_v2' AS check_name, passed, failed_count, details FROM checks",
            "null": "SELECT check_name, NULL::boolean AS passed, failed_count, details FROM checks",
            "null count": "SELECT check_name, passed, NULL AS failed_count, details FROM checks",
            "null details": "SELECT check_name, passed, failed_count, NULL AS details FROM checks",
            "null name": "SELECT NULL AS check_name, passed, failed_count, details FROM checks",
            "negative": "SELECT check_name, FALSE AS passed, -1 AS failed_count, details FROM checks",
            "inconsistent": "SELECT check_name, TRUE AS passed, 1 AS failed_count, details FROM checks",
            "type": "SELECT check_name, 1 AS passed, failed_count, details FROM checks",
            "shape": "SELECT check_name, passed, failed_count FROM checks",
            "extra results": "SELECT * FROM checks; SELECT 1",
        }
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            with (self.tmp_dir / "refunds.csv").open("a", encoding="utf-8", newline="") as f:
                csv.writer(f).writerow(["LATE", "ORD000002", "ITM0000002", "USD", "succeeded", "400",
                                        "2026-10-03T04:00:00Z", "2026-10-05T02:00:00Z"])
            for label, projection in bad_queries.items():
                with self.subTest(label=label):
                    quality.write_text(f"WITH checks AS ({original}) {projection}", encoding="utf-8")
                    self._assert_failed_sync(api, "QUALITY_CONTRACT_ERROR", sql_dir=sql_dir)
                    report = run_check(self.db_url, sql_dir=sql_dir)
                    self.assertFalse(report["passed"])
                    self.assertEqual(report["coverage"]["SQL"], "FAIL")
                    self.assertIn("QUALITY_CONTRACT_ERROR", report["reconciliation_errors"][0])
                    self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
            with patch("commerce_hub.pipeline.run_check", partial(run_check, sql_dir=sql_dir)):
                code, output = self._check_cli("--sql-only")
                self.assertEqual(code, 1)
                self.assertIn("[FAIL] SQL", output)
                self.assertIn("QUALITY_CONTRACT_ERROR", output)
            with psycopg.connect(self.db_url) as conn:
                stored = conn.execute(
                    """SELECT count(*) FROM ops.quality_results JOIN ops.pipeline_runs USING (run_id)
                       WHERE status = 'failed'"""
                ).fetchone()
                self.assertEqual(stored, (0,))
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((recovered.new_raw_versions, recovered.refunds_published), (0, 1))
            report = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertTrue(report["passed"])
            self.assertEqual(len(report["checks"]), 14)
            self.assertEqual(report["db_totals"]["net_sales_cents"], 3800)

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

    def test_snapshot_rejects_duplicate_ids_before_filtering_in_either_order(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        before = self._published_state()
        first, *others = json.loads(path.read_text(encoding="utf-8"))
        future = dict(first, order_id=" ORD000001 ", updated_at=NEXT_TIME.isoformat())
        boundary = dict(first, updated_at=BASE_TIME.isoformat())
        for original, repeated, reason in (
            (first, first, "DUPLICATE_ORDER_ID"),
            (first, future, "DUPLICATE_ORDER_ID"),
            (boundary, future, "DUPLICATE_ORDER_ID"),
            (first, dict(first, customer_id="private-marker"), "VERSION_CONFLICT"),
        ):
            for pair in ([original, repeated], [repeated, original]):
                with self.subTest(reason=reason, updated_at=pair[0]["updated_at"]):
                    path.write_text(json.dumps(pair + others), encoding="utf-8")
                    code, output = self._check_cli()
                    self.assertEqual(code, 1)
                    for detail in ("scope=snapshot", "snapshot=DRIFT", "rows=4", "distinct_ids=3",
                                   reason, "ORD000001", "[PASS] SQL", "[SKIP] reference totals"):
                        self.assertIn(detail, output)
                    self.assertNotIn("private-marker", output)
        self.assertEqual(self._published_state(), before)

    def test_order_versions_are_allowed_only_in_changes_and_sql_only_skips_files(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        first = json.loads(path.read_text(encoding="utf-8"))[0]
        older = dict(first, updated_at="2026-09-30T10:01:00Z")
        path.write_text(json.dumps([first, older, first]), encoding="utf-8")
        (self.tmp_dir / "refunds.csv").unlink()
        changes = run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)
        self.assertTrue(changes["passed"], changes["reconciliation_errors"])
        self.assertEqual((changes["scope"], changes["snapshot_status"]), ("changes", "UNKNOWN"))
        counts = changes["source_counts"]["orders"]
        self.assertEqual((counts["rows"], counts["distinct_ids"], counts["eligible"]), (3, 1, 3))
        code, output = self._check_cli("--json")
        self.assertEqual(code, 1)
        incomplete = json.loads(output)
        self.assertEqual(incomplete["scope"], "incomplete")
        self.assertEqual(incomplete["source_counts"]["orders"]["error_code"], "DUPLICATE_ORDER_ID")
        self.assertIsNone(incomplete["source_counts"]["refunds"])
        code, output = self._check_cli("--sql-only", "--json")
        self.assertEqual(code, 0, output)
        self.assertIsNone(json.loads(output)["source_counts"]["orders"])

    def test_invalid_snapshot_keys_report_only_safe_diagnostics(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        for content, field, oid in (
            ("{", "orders.json", None),
            ("[null]", "orders.json", None),
            ('[{"order_id": " "}]', "order_id", None),
            ('[{"order_id":" A ","updated_at":"private-marker"}]', "updated_at", "A"),
        ):
            with self.subTest(field=field):
                path.write_text(content, encoding="utf-8")
                code, output = self._check_cli("--require-current", "--json")
                self.assertEqual(code, 1)
                self.assertNotIn("private-marker", output)
                report = json.loads(output)
                error = report["source_counts"]["orders"]
                self.assertEqual((error["error_code"], error["field"], error["order_id"]),
                                 ("INVALID_SNAPSHOT", field, oid))
                self.assertEqual(report["coverage"]["SQL"], "PASS")
                self.assertEqual(report["coverage"]["refunds.csv"], "PASS")

    def test_conflicting_502_row_snapshot_preserves_publication_and_recovers(self) -> None:
        path = self.tmp_dir / "orders.json"
        template = json.loads(path.read_text(encoding="utf-8"))[0]
        refunds = self.tmp_dir / "refunds.csv"
        refunds.write_text(refunds.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
        rows = []
        for number in range(1, 502):
            row = deepcopy(template)
            row["order_id"] = f"O{number:04d}"
            row["items"][0]["item_id"] = f"I{number:04d}"
            rows.append(row)
        path.write_text(json.dumps(rows[:10]), encoding="utf-8")
        with _ApiServerContext(path) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        changed = deepcopy(rows[499])
        changed["items"][0]["unit_price_cents"] += 50
        changed["total_cents"] += 100
        changed["customer_id"] = "private-marker"
        for prior_runs, index in enumerate((499, 500), start=1):
            bad = rows.copy()
            bad.insert(index, changed)
            path.write_text(json.dumps(bad), encoding="utf-8")
            code, output = self._check_cli("--json")
            self.assertEqual(code, 1)
            self.assertNotIn("private-marker", output)
            counts = json.loads(output)["source_counts"]["orders"]
            self.assertEqual((counts["rows"], counts["distinct_ids"]), (502, 501))
            self.assertEqual((counts["error_code"], counts["order_id"]), ("VERSION_CONFLICT", "O0500"))
            with _ApiServerContext(path) as api:
                # Creating the API alone cannot create a sync or move the checkpoint.
                with psycopg.connect(self.db_url) as conn:
                    count, = conn.execute("SELECT count(*) FROM ops.pipeline_runs").fetchone()
                    self.assertEqual(count, prior_runs)
                self._assert_failed_sync(api, "VERSION_CONFLICT", full=True)
            report = run_check(self.db_url)
            self.assertEqual((report["run_id"], report["db_totals"]["net_sales_cents"]), (first.run_id, 18000))
            with psycopg.connect(self.db_url) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM raw.records").fetchone(), (10,))
                source, oid, reason = conn.execute(
                    "SELECT source_type, source_id, error_message FROM ops.quarantine ORDER BY run_id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual((source, oid), ("order", "O0500"))
                self.assertNotIn("private-marker", reason)

        path.write_text(json.dumps(rows), encoding="utf-8")
        with _ApiServerContext(path) as api:
            fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            self.assertEqual((fixed.orders_fetched, fixed.orders_published, fixed.new_raw_versions), (501, 491, 491))
            rerun = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            self.assertEqual((rerun.orders_published, rerun.new_raw_versions), (0, 0))
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["snapshot_status"], "CURRENT")
        self.assertEqual(report["db_totals"]["net_sales_cents"], 901800)

    def test_invalid_integer_is_quarantined_with_refund_id_and_field(self) -> None:
        path = self.tmp_dir / "refunds.csv"
        original = path.read_text(encoding="utf-8")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            path.write_text(original.replace(",600,", ",--5,"), encoding="utf-8")
            self._assert_failed_sync(api, "VALIDATION_ERROR")
            with psycopg.connect(self.db_url) as conn:
                source, rid, error = conn.execute(
                    "SELECT source_type, source_id, error_message FROM ops.quarantine"
                ).fetchone()
                self.assertEqual((source, rid), ("refund", "REF000001"))
                self.assertIn("amount_cents", error)
            path.write_text(original, encoding="utf-8")
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)

    def _prepare_item_replacement(self) -> int:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[0]["updated_at"] = BASE_TIME.isoformat()
        orders[0]["items"][0]["item_id"] = "REPLACEMENT"
        path.write_text(json.dumps(orders), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        moved = refunds.read_text(encoding="utf-8").replace("ITM0000001", "REPLACEMENT")
        refunds.write_text(moved.replace("2026-10-02T05:05:00Z", BASE_TIME.isoformat()), encoding="utf-8")
        return first.run_id

    def test_atomic_item_replacement_keeps_one_refund_and_original_owner(self) -> None:
        first = self._prepare_item_replacement()
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((second.orders_published, second.refunds_published, second.new_raw_versions), (1, 1, 2))
            report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
            self.assertTrue(report["passed"], report["reconciliation_errors"])
            self.assertEqual((report["run_id"], report["snapshot_status"]), (second.run_id, "CURRENT"))
            self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            self.assertEqual((replay.orders_published, replay.refunds_published, replay.new_raw_versions), (0, 0, 0))

        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT refund_id, order_id, item_id, amount_cents, published_run_id FROM stg.refunds"
            ).fetchall(), [("REF000001", "ORD000001", "REPLACEMENT", 600, second.run_id)])
            self.assertEqual(conn.execute(
                "SELECT item_id, published_run_id FROM stg.order_items ORDER BY order_id"
            ).fetchall(), [("REPLACEMENT", second.run_id), ("ITM0000002", first), ("ITM0000003", first)])
            self.assertEqual(conn.execute(
                "SELECT item_id, first_known_run_id FROM raw.item_owners WHERE order_id='ORD000001' ORDER BY item_id"
            ).fetchall(), [("ITM0000001", first), ("REPLACEMENT", second.run_id)])
            self.assertEqual(conn.execute(
                """SELECT source_id, array_agg(published_run_id ORDER BY source_updated_at)
                   FROM raw.accepted_versions WHERE source_id IN ('ORD000001','REF000001')
                   GROUP BY source_id ORDER BY source_id"""
            ).fetchall(), [(key, [first, second.run_id]) for key in ("ORD000001", "REF000001")])
        with psycopg.connect(
            self.db_url, user="hub_reader", password=os.environ.get("READER_PASSWORD", "hub_reader_password")
        ) as reader:
            products = reader.execute((DASHBOARD_DIR / "04_product_sales_sku.sql").read_text(encoding="utf-8"))
            self.assertEqual([row[3:] for row in products if row[0] == "SKU-001"], [(18, 6, 12)])

    def _assert_replacement_rejected(
        self, api: _ApiServerContext, code: str, source: str, key: str, reason: str, **options
    ) -> None:
        raw = "SELECT source_id, payload_hash, first_seen_run_id FROM raw.records"
        with psycopg.connect(self.db_url) as conn:
            before = conn.execute(raw).fetchall()
        self._assert_failed_sync(api, code, **options)
        with psycopg.connect(self.db_url) as conn:
            run, new, orders, refunds = conn.execute(
                """SELECT run_id, new_raw_versions, orders_published, refunds_published
                   FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 1"""
            ).fetchone()
            self.assertEqual((orders, refunds), (0, 0))
            error, = conn.execute(
                "SELECT source_type, source_id, error_message FROM ops.quarantine WHERE run_id=%s", (run,)
            ).fetchall()
            self.assertEqual(error[:2], (source, key))
            self.assertIn(reason, error[2])
            # Each fixture contains three orders. Unchanged orders are already in raw.
            rows = json.loads((self.tmp_dir / "orders.json").read_text(encoding="utf-8"))
            rows.extend(read_refunds_csv(self.tmp_dir / "refunds.csv"))
            hashes = {(r.get("refund_id", r["order_id"]), canonical_payload_hash(r)) for r in rows}
            added = hashes - {(source_id, digest) for source_id, digest, _ in before}
            self.assertEqual(new, len(added))
            self.assertCountEqual(conn.execute(raw).fetchall(), before + [(k, h, run) for k, h in added])

    def test_replacement_rejects_missing_invalid_and_conflicting_refunds(self) -> None:
        self._prepare_item_replacement()
        path = self.tmp_dir / "refunds.csv"
        header, moved = path.read_text(encoding="utf-8").splitlines()
        other = moved.replace("REPLACEMENT", "ITM0000002")
        excess = moved.replace("REF000001", "EXTRA").replace(",600,", ",1201,")
        cases = [
            ("omitted", [], "ITM0000001 not in order"),
            ("not moved", [moved.replace("REPLACEMENT", "ITM0000001")], "ITM0000001 not in order"),
            ("foreign item", [other], "ITM0000002 not in order"),
            ("foreign order", [other.replace("ORD000001", "ORD000002")], "ORD000002"),
        ]
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            for name, rows, reason in cases:
                with self.subTest(name=name):
                    path.write_text("\n".join([header, *rows]) + "\n", encoding="utf-8")
                    self._assert_replacement_rejected(api, "VALIDATION_ERROR", "refund", "REF000001", reason)
            pending = moved.replace(BASE_TIME.isoformat(), NEXT_TIME.isoformat())
            path.write_text("\n".join([header, pending]), encoding="utf-8")
            self._assert_replacement_rejected(
                api, "PENDING_REFUND_MOVE", "refund", "REF000001", NEXT_TIME.isoformat()
            )
            path.write_text("\n".join([header, moved, excess]), encoding="utf-8")
            self._assert_replacement_rejected(api, "VALIDATION_ERROR", "order_item", "REPLACEMENT", "Over-refund")
            path.write_text("\n".join([header, moved, moved.replace(",600,", ",500,")]), encoding="utf-8")
            self._assert_replacement_rejected(api, "VERSION_CONFLICT", "refund", "REF000001", "Version conflict")

    def test_refund_line_change_requires_a_new_order_version_in_the_batch(self) -> None:
        # Both lines exist and can cover the refund. An isolated CSV edit must
        # still wait for the corresponding order revision.
        path = self.tmp_dir / "orders.json"
        orders = json.loads(path.read_text(encoding="utf-8"))
        item = orders[0]["items"][0]
        item.update(quantity=1, discount_cents=100)
        orders[0]["items"].append(dict(item, item_id="SECOND"))
        path.write_text(json.dumps(orders), encoding="utf-8")
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            refunds = self.tmp_dir / "refunds.csv"
            moved = refunds.read_text(encoding="utf-8").replace("ITM0000001", "SECOND")
            refunds.write_text(moved.replace("2026-10-02T05:05:00Z", BASE_TIME.isoformat()), encoding="utf-8")
            self._assert_replacement_rejected(
                api, "VALIDATION_ERROR", "refund", "REF000001", "newer version of order ORD000001", full=True
            )
        orders[0]["updated_at"] = "2026-10-05T01:00:00Z"
        path.write_text(json.dumps(orders), encoding="utf-8")
        with _ApiServerContext(path) as api:
            fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
        self.assertEqual((fixed.orders_published, fixed.refunds_published, fixed.new_raw_versions), (1, 1, 1))
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])

    def _prepare_pending_move(self, *, order_time: str = "2026-10-05T01:00:00Z") -> str:
        """C5: both lines remain valid, but the CSV move is exactly at the next cutoff."""
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[0]["updated_at"] = order_time
        line = orders[0]["items"][0]
        line.update(quantity=1, discount_cents=0)
        orders[0]["items"].append(dict(line, item_id="NEW", unit_price_cents=800))
        path.write_text(json.dumps(orders), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        original = refunds.read_text(encoding="utf-8")
        move = original.replace("ITM0000001", "NEW").replace("2026-10-02T05:05:00Z", NEXT_TIME.isoformat())
        refunds.write_text(move, encoding="utf-8")
        return original

    def test_pending_refund_move_preserves_order_for_incremental_retry(self) -> None:
        self._prepare_pending_move()
        after = datetime(2026, 10, 7, tzinfo=timezone.utc)
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_replacement_rejected(
                api, "PENDING_REFUND_MOVE", "refund", "REF000001", NEXT_TIME.isoformat()
            )
            with psycopg.connect(self.db_url) as conn:
                failed = conn.execute("""
                    SELECT run_id, error_message, new_raw_versions, refunds_pending,
                           (SELECT count(*) FROM ops.quality_results q WHERE q.run_id = r.run_id)
                    FROM ops.pipeline_runs r ORDER BY run_id DESC LIMIT 1
                """).fetchone()
                self.assertEqual((failed[0], *failed[2:]), (2, 2, 1, 0))
                for value in ("REF000001", "ORD000001", "ITM0000001", "NEW", "upper >"):
                    self.assertIn(value, failed[1])
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM raw.records WHERE first_seen_run_id=2"
                ).fetchone(), (2,))
            held = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual((held["run_id"], held["db_totals"]["net_sales_cents"]), (1, 4200))
            self.assertEqual(held["snapshot_status"], "UNKNOWN")
            retry = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=after)
            self.assertEqual(retry.window_lower, datetime(2026, 10, 3, tzinfo=timezone.utc))
            self.assertEqual((retry.orders_published, retry.refunds_published, retry.new_raw_versions), (1, 1, 0))
            with psycopg.connect(self.db_url) as conn:
                self.assertEqual(conn.execute(
                    "SELECT refund_id, item_id, published_run_id FROM stg.refunds"
                ).fetchall(), [("REF000001", "NEW", retry.run_id)])
                self.assertEqual(conn.execute("""
                    SELECT item_id, first_known_run_id FROM raw.item_owners
                    WHERE order_id='ORD000001' ORDER BY item_id
                """).fetchall(), [("ITM0000001", 1), ("NEW", retry.run_id)])
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM raw.accepted_versions WHERE published_run_id=%s", (retry.run_id,)
                ).fetchone(), (2,))
                self.assertEqual(conn.execute(
                    "SELECT count(*) FROM ops.quality_results WHERE run_id=%s AND passed", (retry.run_id,)
                ).fetchone(), (14,))
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=after)
            self.assertEqual((replay.new_raw_versions, replay.orders_published, replay.refunds_published), (0, 0, 0))
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertTrue(report["passed"], report["reconciliation_errors"])
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)

    def test_pending_move_outside_lookback_needs_full_retry_and_survives_sql_failure(self) -> None:
        self._prepare_pending_move(order_time="2026-10-02T01:00:00Z")
        after = datetime(2026, 10, 7, tzinfo=timezone.utc)
        sql_dir = self.tmp_dir / "sql"
        shutil.copytree(ROOT_DIR / "sql", sql_dir)
        (sql_dir / "003_quality_checks.sql").write_text("""
            DO $$ BEGIN
                IF EXISTS (SELECT FROM stg.refunds WHERE refund_id='REF000001' AND item_id='NEW')
                   AND EXISTS (SELECT FROM raw.item_owners WHERE item_id='NEW') THEN
                    RAISE EXCEPTION 'failure after pending move';
                END IF;
            END $$;
        """, encoding="utf-8")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_replacement_rejected(
                api, "PENDING_REFUND_MOVE", "refund", "REF000001", NEXT_TIME.isoformat(), full=True
            )
            self._assert_replacement_rejected(
                api, "VALIDATION_ERROR", "refund", "REF000001", "NEW not in order", upper_override=after
            )
            self._assert_replacement_rejected(
                api, "PUBLISH_ERROR", "batch", "publish", "failure after pending move",
                sql_dir=sql_dir, full=True, upper_override=after,
            )
            retry = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=after)
            self.assertEqual((retry.orders_published, retry.refunds_published, retry.new_raw_versions), (1, 1, 0))
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertTrue(report["passed"], report["reconciliation_errors"])
        self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)

    def test_superseded_pending_move_does_not_reserve_a_refund_version(self) -> None:
        original = self._prepare_pending_move()
        path = self.tmp_dir / "refunds.csv"
        move = path.read_text(encoding="utf-8").splitlines()[1]
        correction = original.splitlines()[1].replace("2026-10-02T05:05:00Z", "2026-10-06T01:00:00Z")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_failed_sync(api, "PENDING_REFUND_MOVE")
            # A later correction keeps the original item. Neither future row is payable yet.
            path.write_text(original + correction + "\n" + move + "\n", encoding="utf-8")
            result = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((result.orders_published, result.refunds_published, result.refunds_pending), (1, 0, 2))
            check = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual((check["snapshot_status"], check["db_totals"]["net_sales_cents"]), ("PENDING", 4200))
            later = run_sync(
                self.db_url, api.base_url, self.tmp_dir, upper_override=datetime(2026, 10, 7, tzinfo=timezone.utc)
            )
            self.assertEqual((later.orders_published, later.refunds_published, later.new_raw_versions), (0, 1, 0))
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])

    def test_withdrawn_pending_move_does_not_delete_or_replay_from_raw(self) -> None:
        original = self._prepare_pending_move()
        path = self.tmp_dir / "refunds.csv"
        move = path.read_text(encoding="utf-8")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_failed_sync(api, "PENDING_REFUND_MOVE")
            path.write_text(original.splitlines()[0] + "\n", encoding="utf-8")
            result = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((result.orders_published, result.refunds_published, result.refunds_pending), (1, 0, 0))
            with psycopg.connect(self.db_url) as conn:
                self.assertEqual(conn.execute(
                    "SELECT item_id, amount_cents, published_run_id FROM stg.refunds"
                ).fetchall(), [("ITM0000001", 600, 1)])
            # Now the move arrives without a new revision. Full extraction cannot manufacture one.
            path.write_text(move, encoding="utf-8")
            self._assert_replacement_rejected(
                api, "VALIDATION_ERROR", "refund", "REF000001", "newer version of order ORD000001",
                full=True, upper_override=datetime(2026, 10, 7, tzinfo=timezone.utc),
            )

    def test_pending_move_holds_independent_order_until_refund_is_corrected(self) -> None:
        self._prepare_pending_move()
        path = self.tmp_dir / "orders.json"
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[1].update(updated_at="2026-10-05T02:00:00Z", channel="marketplace")
        path.write_text(json.dumps(orders), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        move = refunds.read_text(encoding="utf-8")
        after = datetime(2026, 10, 7, tzinfo=timezone.utc)
        with _ApiServerContext(path) as api:
            self._assert_replacement_rejected(api, "PENDING_REFUND_MOVE", "refund", "REF000001", "NEW")
            # These observations never reserved the pending timestamp.
            refunds.write_text(move.replace("ORD000001,NEW", "ORD000002,ITM0000002"), encoding="utf-8")
            self._assert_replacement_rejected(api, "VALIDATION_ERROR", "refund", "REF000001", "ORD000002")
            refunds.write_text(move + move.splitlines()[1].replace(",600,", ",550,") + "\n", encoding="utf-8")
            self._assert_replacement_rejected(api, "VERSION_CONFLICT", "refund", "REF000001", "Version conflict")
            refunds.write_text(move.replace(",600,", ",801,"), encoding="utf-8")
            self._assert_replacement_rejected(
                api, "VALIDATION_ERROR", "order_item", "NEW", "Over-refund", upper_override=after
            )
            refunds.write_text(move, encoding="utf-8")
            retry = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=after)
            self.assertEqual((retry.orders_published, retry.refunds_published, retry.new_raw_versions), (2, 1, 0))
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])

    def test_replacement_sql_failure_rolls_back_and_retries_existing_raw(self) -> None:
        self._prepare_item_replacement()
        sql_dir = self.tmp_dir / "sql"
        shutil.copytree(ROOT_DIR / "sql", sql_dir)
        (sql_dir / "003_quality_checks.sql").write_text("""
            DO $$ BEGIN
                IF EXISTS (SELECT 1 FROM stg.refunds WHERE item_id='REPLACEMENT')
                   AND NOT EXISTS (SELECT 1 FROM stg.order_items WHERE item_id='ITM0000001')
                   AND EXISTS (SELECT 1 FROM raw.item_owners WHERE item_id='REPLACEMENT') THEN
                    RAISE EXCEPTION 'failure after refund replacement';
                END IF;
            END $$;
        """, encoding="utf-8")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            self._assert_replacement_rejected(
                api, "PUBLISH_ERROR", "batch", "publish", "failure after refund replacement", sql_dir=sql_dir
            )
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((recovered.orders_published, recovered.refunds_published, recovered.new_raw_versions),
                             (1, 1, 0))
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])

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

    def test_superseded_order_and_refund_conflicts_and_exact_replay(self) -> None:
        path = self.tmp_dir / "orders.json"
        order = json.loads(path.read_text(encoding="utf-8"))[1]
        refunds = self.tmp_dir / "refunds.csv"
        original = refunds.read_text(encoding="utf-8")
        newer = original.replace(",600,", ",700,").replace("05:05:00Z", "05:07:00Z")
        with _ApiServerContext(path) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            revised = dict(order, updated_at=BASE_TIME.isoformat(), channel="marketplace")
            refunds.write_text(newer, encoding="utf-8")
            with patch.object(OrdersApiClient, "fetch_orders", return_value=[revised]):
                second = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((second.orders_published, second.refunds_published), (1, 1))
            orders = json.loads(path.read_text(encoding="utf-8"))
            orders[1] = revised
            path.write_text(json.dumps(orders), encoding="utf-8")

            # The original timestamp no longer exists in staging. Check even
            # when a newer refund is present in the same file.
            changed = original.splitlines()[1].replace(",600,", ",800,")
            refunds.write_text(newer + changed + "\n", encoding="utf-8")
            before = self._published_state()
            report = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual(self._published_state(), before)
            self.assertFalse(report["passed"])
            self.assertEqual(report["db_totals"]["net_sales_cents"], 4100)
            self.assertEqual((report["checkpoint_status"], report["snapshot_status"]), ("PASS", "DRIFT"))
            self.assertEqual(report["history_status"], "FAIL")
            issue, = report["history_issues"]
            self.assertEqual((issue["code"], issue["id"], issue["published_run_id"]),
                             ("VERSION_CONFLICT", "REF000001", first.run_id))
            changes = run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)
            self.assertEqual(changes["history_issues"], [issue])
            self.assertEqual(changes["snapshot_status"], "UNKNOWN")
            self._assert_failed_sync(api, "VERSION_CONFLICT")
            refunds.write_text(newer + original.splitlines()[1] + "\n", encoding="utf-8")
            clean = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
            self.assertTrue(clean["passed"], clean["reconciliation_errors"])
            old_order = dict(order, customer_id="CHANGED")
            path.write_text(json.dumps([revised, old_order]), encoding="utf-8")
            old = run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)
            issue, = old["history_issues"]
            self.assertEqual((issue["source"], issue["id"], issue["published_run_id"]),
                             ("order", order["order_id"], first.run_id))
            refunds.write_text(original, encoding="utf-8")
            with patch.object(OrdersApiClient, "fetch_orders", return_value=[old_order]):
                self._assert_failed_sync(api, "VERSION_CONFLICT", full=True)
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            self.assertEqual((replay.new_raw_versions, replay.orders_published, replay.refunds_published), (0, 0, 0))
        with psycopg.connect(self.db_url) as conn:
            rows = conn.execute(
                """SELECT source_type, array_agg(published_run_id ORDER BY source_updated_at)
                   FROM raw.accepted_versions WHERE source_id IN ('ORD000002', 'REF000001')
                   GROUP BY source_type ORDER BY source_type"""
            ).fetchall()
            self.assertEqual(rows, [(t, [first.run_id, second.run_id]) for t in ("order", "refund")])
            self.assertEqual(conn.execute("SELECT amount_cents FROM stg.refunds").fetchone(), (700,))
            self.assertEqual(conn.execute("SELECT channel FROM stg.orders WHERE order_id='ORD000002'").fetchone(),
                             ("marketplace",))

    def test_removed_item_keeps_first_owner_and_rejected_order_does_not_reserve_version(self) -> None:
        path = self.tmp_dir / "orders.json"
        _, owner, other = json.loads(path.read_text(encoding="utf-8"))
        with _ApiServerContext(path) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            owner["updated_at"] = BASE_TIME.isoformat()
            owner["items"][0]["item_id"] = "REPLACEMENT"
            with patch.object(OrdersApiClient, "fetch_orders", return_value=[owner]):
                run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            other["updated_at"] = "2026-10-05T12:00:00Z"
            other["items"][0]["item_id"] = "ITM0000002"
            path.write_text(json.dumps([other]), encoding="utf-8")
            issue, = run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)["history_issues"]
            self.assertEqual((issue["code"], issue["id"], issue["owner_id"], issue["published_run_id"]),
                             ("ITEM_OWNER_CONFLICT", "ITM0000002", "ORD000002", first.run_id))
            self.assertEqual(issue["updated_at"], "2026-10-05T12:00:00+00:00")
            with patch.object(OrdersApiClient, "fetch_orders", return_value=[other]):
                self._assert_failed_sync(api, "VALIDATION_ERROR")
                other["items"][0]["item_id"] = "CORRECTED"
                path.write_text(json.dumps([other]), encoding="utf-8")
                self.assertEqual(run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)["history_status"],
                                 "PASS")
                fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(fixed.orders_published, 1)
        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT order_id, first_known_run_id FROM raw.item_owners WHERE item_id='ITM0000002'"
            ).fetchone(), ("ORD000002", first.run_id))

    def test_bad_source_time_has_one_identity_and_one_observation_per_failed_run(self) -> None:
        path = self.tmp_dir / "orders.json"
        order = json.loads(path.read_text(encoding="utf-8"))[1]
        refunds = self.tmp_dir / "refunds.csv"
        original = refunds.read_text(encoding="utf-8")
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            refunds.write_text(original.replace("2026-10-02T05:05:00Z", "bad"), encoding="utf-8")
            for upper in (BASE_TIME, NEXT_TIME):
                self._assert_failed_sync(api, "VALIDATION_ERROR", upper_override=upper)
            refunds.write_text(original, encoding="utf-8")
            page = {"orders": [dict(order, updated_at="bad")], "next_cursor": None}
            with patch.object(OrdersApiClient, "_get_json", return_value=page):
                for upper in (BASE_TIME, NEXT_TIME):
                    self._assert_failed_sync(api, "EXTRACT_ERROR", upper_override=upper)
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
        with psycopg.connect(self.db_url) as conn:
            rows = conn.execute(
                """SELECT r.source_type, count(DISTINCT r.id), count(DISTINCT o.run_id),
                          min(o.run_id) = min(r.first_seen_run_id), sum(p.new_raw_versions)
                   FROM raw.records r JOIN raw.invalid_observations o ON o.record_id = r.id
                   JOIN ops.pipeline_runs p USING (run_id)
                   WHERE r.source_updated_at IS NULL AND p.status='failed'
                   GROUP BY r.source_type ORDER BY r.source_type"""
            ).fetchall()
            self.assertEqual(rows, [(t, 1, 2, True, 1) for t in ("order", "refund")])

    def test_rejected_and_deferred_refunds_do_not_claim_a_version(self) -> None:
        path = self.tmp_dir / "refunds.csv"
        original = path.read_text(encoding="utf-8")
        deferred = original.replace("2026-10-02T05:05:00Z", BASE_TIME.isoformat())
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            path.write_text(deferred, encoding="utf-8")
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self.assertEqual(first.refunds_published, 0)
            path.write_text(deferred.replace(",600,", ",9999,"), encoding="utf-8")
            self._assert_failed_sync(api, "VALIDATION_ERROR")
            path.write_text(deferred.replace(",600,", ",500,"), encoding="utf-8")
            fixed = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(fixed.refunds_published, 1)
        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT count(*) FROM raw.records WHERE source_type='refund'"
            ).fetchone(), (3,))
            self.assertEqual(conn.execute(
                "SELECT published_run_id FROM raw.accepted_versions WHERE source_type='refund'"
            ).fetchall(), [(fixed.run_id,)])

    def test_legacy_migration_uses_publication_proof_and_survives_reapplication(self) -> None:
        # Build the pre-migration schema and simulate a version first seen on
        # failure, later published, plus a different hash never published.
        sql = ROOT_DIR / "sql"
        migration = (sql / "004_accepted_history.sql").read_text(encoding="utf-8")
        with psycopg.connect(self.db_url) as conn:
            conn.execute((sql / "001_schema.sql").read_text(encoding="utf-8"))
            conn.execute("""
                INSERT INTO ops.pipeline_runs (status, mode, window_lower, window_upper)
                VALUES ('failed', 'full', now(), now()), ('success', 'full', now(), now());
                INSERT INTO stg.orders (order_id, customer_id, channel, status, created_at, paid_at, updated_at,
                                        currency, shipping_cents, tax_cents, total_cents, payload_hash, published_run_id)
                VALUES ('O', 'C', 'web', 'paid', now(), now(), now(), 'USD', 0, 0, 10, 'accepted', 2);
                INSERT INTO stg.order_items VALUES ('I','O','SKU','Product',1,10,0,2);
                INSERT INTO stg.refunds VALUES ('R','O','I','USD','succeeded',5,now(),now(),'refunded',2);
                INSERT INTO raw.records (source_type, source_id, source_updated_at, payload_hash, payload, first_seen_run_id)
                VALUES ('order','O',now(),'accepted','{}',1), ('order','O',now(),'unknown','{}',2);
            """)
            conn.commit()
            conn.execute(migration)
            conn.rollback()
            self.assertIsNone(conn.execute("SELECT to_regclass('raw.accepted_versions')").fetchone()[0])
            init_schema(conn)
            init_schema(conn)
            self.assertEqual(conn.execute(
                "SELECT payload_hash, published_run_id FROM raw.accepted_versions ORDER BY source_type"
            ).fetchall(), [("accepted", 2), ("refunded", 2)])
            self.assertEqual(conn.execute(
                "SELECT orders_published, refunds_published, refunds_pending FROM ops.pipeline_runs"
            ).fetchall(), [(None, None, None)] * 2)
            self.assertEqual(conn.execute("SELECT * FROM raw.item_owners").fetchall(), [("I", "O", 2)])
            self.assertEqual(conn.execute(
                "SELECT payload_hash FROM raw.unverified_legacy u JOIN raw.records r ON r.id=u.record_id"
            ).fetchall(), [("unknown",)])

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
            original = (ROOT_DIR / "sql" / quality.name).read_text(encoding="utf-8").strip().removesuffix(";")
            quality.write_text(f"""
                WITH original AS ({original})
                SELECT check_name, check_name <> 'orders_have_items' AS passed,
                       CASE WHEN check_name = 'orders_have_items' THEN 1 ELSE 0 END AS failed_count,
                       'sentinel' AS details FROM original
            """, encoding="utf-8")
            self._assert_failed_sync(api, "QUALITY_CHECK_FAILED", sql_dir=sql_dir)
            with patch("commerce_hub.pipeline.run_check", partial(run_check, sql_dir=sql_dir)):
                code, output = self._check_cli("--sql-only")
                self.assertEqual(code, 1)
                self.assertIn("[FAIL] orders_have_items (failed_count=1)", output)
                self.assertNotIn("QUALITY_CONTRACT_ERROR", output)
            with psycopg.connect(self.db_url) as conn:
                failed = conn.execute(
                    "SELECT check_name, failed_count FROM ops.quality_results WHERE NOT passed"
                ).fetchall()
            self.assertEqual(failed, [("orders_have_items", 1)])
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((recovered.new_raw_versions, recovered.refunds_published), (0, 1))
            with psycopg.connect(self.db_url) as conn:
                rows = conn.execute(
                    """
                    SELECT q.error_code, a.published_run_id FROM raw.records r
                    JOIN raw.accepted_versions a USING (source_type, source_id, source_updated_at, payload_hash)
                    JOIN ops.quarantine q ON q.run_id = r.first_seen_run_id
                    WHERE r.source_id = 'REF_NEW'
                    """
                ).fetchall()
                self.assertEqual(rows, [("READ_SQL_ERROR", recovered.run_id)])
            self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])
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
            with patch("commerce_hub.pipeline.read_refunds_csv", side_effect=KeyboardInterrupt):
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

    def test_five_boundary_refunds_pending_then_published_with_audit(self) -> None:
        path = self.tmp_dir / "refunds.csv"
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            with path.open("a", encoding="utf-8") as f:
                for i in range(5):
                    f.write(f"LATE{i},ORD000001,ITM0000001,USD,succeeded,100,"
                            "2026-10-02T05:00:00Z,2026-10-05T00:00:00Z\n")
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self.assertEqual((first.new_raw_versions, first.refunds_published, first.refunds_pending), (5, 0, 5))
            code, output = self._check_cli("--json", "--record")
            self.assertEqual(code, 0, output)
            pending = json.loads(output)
            self.assertEqual((pending["checkpoint_status"], pending["snapshot_status"]), ("PASS", "PENDING"))
            self.assertEqual(pending["source_counts"]["refunds"]["pending"], 5)
            self.assertEqual(pending["source_counts"]["refunds"]["eligible"], 1)
            self.assertEqual(pending["differences"], [])
            self.assertEqual(pending["db_totals"]["net_sales_cents"], 4200)
            code, output = self._check_cli("--json", "--require-current")
            self.assertEqual(code, 1)
            strict = json.loads(output)
            self.assertEqual((strict["checkpoint_status"], strict["snapshot_status"]), ("PASS", "PENDING"))
            self.assertEqual(strict["coverage"]["require_current"], "FAIL")

            out = io.StringIO()
            with redirect_stdout(out), patch("commerce_hub.pipeline.run_sync", partial(run_sync, upper_override=NEXT_TIME)):
                code = main(["sync", "--database-url", self.db_url, "--data-dir", str(self.tmp_dir),
                             "--api-url", api.base_url, "--json"])
            self.assertEqual(code, 0)
            second = json.loads(out.getvalue())
            self.assertEqual((second["new_raw_versions"], second["refunds_published"], second["refunds_pending"]),
                             (0, 5, 0))
            caught_up = run_check(self.db_url, data_dir=self.tmp_dir, record=True, require_current=True)
            self.assertTrue(caught_up["passed"])
            self.assertEqual(caught_up["snapshot_status"], "CURRENT")
            self.assertEqual(caught_up["source_counts"]["refunds"]["pending"], 0)
            self.assertEqual(caught_up["db_totals"]["net_sales_cents"], 3700)

        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                """SELECT orders_published, refunds_published, refunds_pending
                   FROM ops.pipeline_runs ORDER BY run_id"""
            ).fetchall(), [(3, 1, 0), (0, 0, 5), (0, 5, 0)])
            self.assertEqual(conn.execute(
                """SELECT run_id, window_upper, snapshot_status, source_counts->'refunds'->'pending', checked_at
                   FROM ops.reconciliation_runs ORDER BY check_id"""
            ).fetchall(), [(first.run_id, BASE_TIME, "PENDING", 5, datetime.fromisoformat(pending["checked_at"])),
                           (second["run_id"], NEXT_TIME, "CURRENT", 0, datetime.fromisoformat(caught_up["checked_at"]))])

    def test_missing_old_order_is_diagnosed_and_recovered_by_full_sync(self) -> None:
        path = self.tmp_dir / "orders.json"
        original = path.read_text(encoding="utf-8")
        path.write_text(json.dumps(json.loads(original)[:2]), encoding="utf-8")
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        path.write_text(original, encoding="utf-8")
        with _ApiServerContext(path) as api:
            missed = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual(missed.orders_fetched, 0)
            before = self._published_state()
            code, output = self._check_cli("--json")
            self.assertEqual(code, 1)
            drift = json.loads(output)
            self.assertEqual((drift["checkpoint_status"], drift["snapshot_status"]), ("FAIL", "DRIFT"))
            self.assertEqual(drift["source_counts"]["orders"]["missing"], 1)
            self.assertEqual(drift["differences"], [
                {"source": "orders", "id": "ORD000003", "reason": "missing", "action": "sync --full"}
            ])
            self.assertEqual(drift["db_totals"]["net_sales_cents"], 2200)
            self.assertEqual(self._published_state(), before)
            with psycopg.connect(self.db_url) as conn:
                self.assertEqual(conn.execute("SELECT count(*) FROM ops.reconciliation_runs").fetchone(), (0,))
            code, output = self._check_cli("--record")
            self.assertEqual(code, 1)
            self.assertIn("ORD000003 missing -> sync --full", output)
            recovered = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
            self.assertEqual((recovered.orders_published, recovered.new_raw_versions), (1, 1))
            current = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertEqual(current["snapshot_status"], "CURRENT")
            self.assertEqual(current["db_totals"]["net_sales_cents"], 4200)
            rerun = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
            self.assertEqual((rerun.orders_published, rerun.refunds_published, rerun.new_raw_versions), (0, 0, 0))
        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT run_id, passed, checkpoint_status FROM ops.reconciliation_runs"
            ).fetchall(), [(missed.run_id, False, "FAIL")])

    def test_changes_files_cannot_certify_a_snapshot_or_imply_deletion(self) -> None:
        path = self.tmp_dir / "orders.json"
        refunds = self.tmp_dir / "refunds.csv"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            refunds.write_text(refunds.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
        snapshot = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(snapshot["source_counts"]["refunds"]["missing_from_source"], 1)
        self.assertFalse(snapshot["passed"])
        self.assertEqual(snapshot["coverage"]["reference totals"], "SKIP")
        self.assertEqual(snapshot["db_totals"]["net_sales_cents"], 4200)
        path.write_text(json.dumps(json.loads(path.read_text(encoding="utf-8"))[:1]), encoding="utf-8")
        code, output = self._check_cli("--changes", "--json")
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual((report["scope"], report["checkpoint_status"], report["snapshot_status"]),
                         ("changes", "UNKNOWN", "UNKNOWN"))
        self.assertEqual(report["coverage"]["mart.daily_sales"], "SKIP")
        self.assertEqual(report["differences"], [])
        refunds.unlink()
        missing = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(missing["scope"], "incomplete")
        self.assertIsNone(missing["source_counts"]["refunds"])
        self.assertEqual(missing["snapshot_status"], "UNKNOWN")

    def test_staging_changes_cannot_hide_behind_matching_totals(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        for table, key, change, restore, fields in (
            ("order_items", "item_id='ITM0000001'", "unit_price_cents=1100, discount_cents=400",
             "unit_price_cents=1000, discount_cents=200", ["unit_price_cents", "discount_cents"]),
            ("orders", "order_id='ORD000002'", "customer_id='PRIVATE_CHANGE', paid_at=paid_at + interval '1 minute'",
             "customer_id='CUST00002', paid_at=paid_at - interval '1 minute'", ["customer_id", "paid_at"]),
            ("refunds", "refund_id='REF000001'", "refunded_at=refunded_at + interval '1 minute'",
             "refunded_at=refunded_at - interval '1 minute'", ["refunded_at"]),
        ):
            with self.subTest(table=table):
                with psycopg.connect(self.db_url) as conn:
                    conn.execute(f"UPDATE stg.{table} SET {change} WHERE {key}")
                code, output = self._check_cli("--json", "--require-current", "--record")
                report = json.loads(output)
                with psycopg.connect(self.db_url) as conn:
                    conn.execute(f"UPDATE stg.{table} SET {restore} WHERE {key}")
                self.assertEqual(run_check(self.db_url, data_dir=self.tmp_dir)["snapshot_status"], "CURRENT")
                self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
                self.assertEqual(report["coverage"]["SQL"], "PASS")
                self.assertEqual(report["coverage"]["reference totals"], "PASS")
                self.assertEqual(report["snapshot_status"], "DRIFT")
                self.assertEqual(code, 1)
                self.assertEqual(report["coverage"]["stg." + table], "FAIL")
                self.assertEqual(report["detail_counts"]["stg." + table], len(fields))
                for name in fields:
                    self.assertIn(name, " ".join(report["reconciliation_errors"]))
                for value in ("PRIVATE_CHANGE", "CUST00002", "1100"):
                    self.assertNotIn(value, " ".join(report["reconciliation_errors"]))

    def test_current_publication_requires_owner_version_and_raw(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        for table, key, reason in (
            ("item_owners", "item_id='ITM0000002'", "MISSING_ITEM_OWNER"),
            ("accepted_versions", "source_id='ORD000002'", "MISSING_VERSION"),
            ("records", "source_id='ORD000001'", "MISSING_RAW"),
            ("records", "source_id='REF000001'", "MISSING_RAW"),
        ):
            with self.subTest(table=table, key=key), psycopg.connect(self.db_url) as conn:
                conn.execute(f"CREATE TEMP TABLE backup AS SELECT * FROM raw.{table} WHERE {key}")
                self.assertEqual(conn.execute(f"DELETE FROM raw.{table} WHERE {key}").rowcount, 1)
                conn.commit()
                report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
                self.assertEqual(conn.execute(f"INSERT INTO raw.{table} SELECT * FROM backup").rowcount, 1)
                conn.commit()
                self.assertEqual(run_check(self.db_url, data_dir=self.tmp_dir)["snapshot_status"], "CURRENT")
                self.assertEqual(report["db_totals"]["net_sales_cents"], 4200)
                self.assertEqual(report["history_status"], "FAIL")
                self.assertFalse(report["passed"])
                self.assertIn(reason, " ".join(report["reconciliation_errors"]))
                self.assertEqual(report["history_issues"][0]["code"], reason)
                if reason != "MISSING_VERSION":
                    self.assertEqual((report["checkpoint_status"], report["snapshot_status"]), ("PASS", "DRIFT"))

    def test_offsetting_lines_and_unsuccessful_refunds_have_bounded_diagnostics(self) -> None:
        path = self.tmp_dir / "orders.json"
        orders = json.loads(path.read_text(encoding="utf-8"))
        line = orders[1]["items"][0]
        orders[1]["items"] = [dict(line, item_id=f"PART{i:02}", unit_price_cents=50) for i in range(20)]
        path.write_text(json.dumps(orders), encoding="utf-8")
        with (self.tmp_dir / "refunds.csv").open("a", encoding="utf-8") as fh:
            fh.write("FAILED,ORD000002,PART00,USD,failed,10,2026-10-02T05:00:00Z,2026-10-02T05:05:00Z\n")
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                UPDATE stg.order_items SET unit_price_cents = CASE WHEN item_id < 'PART10' THEN 51 ELSE 49 END
                WHERE order_id = 'ORD000002';
                UPDATE stg.refunds SET status='pending', amount_cents=11, item_id='PART01' WHERE refund_id='FAILED'
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["snapshot_status"], "DRIFT")
        self.assertEqual(report["detail_counts"], {"stg.orders": 0, "stg.order_items": 20, "stg.refunds": 3})
        self.assertEqual(report["coverage"]["mart.product_sales"], "PASS")
        self.assertEqual(report["coverage"]["reference totals"], "PASS")
        errors = " ".join(report["reconciliation_errors"])
        self.assertEqual(errors.count("unit_price_cents"), 10)
        for field in ("status", "amount_cents", "item_id"):
            self.assertIn(field, errors)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("DELETE FROM raw.item_owners WHERE order_id='ORD000002'")
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["history_issue_count"], 20)
        self.assertEqual(len(report["history_issues"]), 10)
        self.assertEqual(report["history_status"], "FAIL")
        # Changes for another order do not claim to verify the whole publication.
        changes = self.tmp_dir / "changes"
        changes.mkdir()
        (changes / "orders.json").write_text(json.dumps(orders[:1]), encoding="utf-8")
        subset = run_check(self.db_url, data_dir=changes, changes_only=True)
        self.assertEqual((subset["history_status"], subset["snapshot_status"]), ("PASS", "UNKNOWN"))
        self.assertTrue(subset["passed"])

    def test_item_run_and_raw_proof_must_belong_to_publication(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=NEXT_TIME)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                UPDATE raw.records SET source_id='  ORD000002 ' WHERE source_id='ORD000002';
                UPDATE stg.order_items SET published_run_id=2 WHERE item_id='ITM0000001';
                UPDATE raw.item_owners SET first_known_run_id=2 WHERE item_id='ITM0000003';
                UPDATE raw.records SET first_seen_run_id=2 WHERE source_id='REF000001';
                UPDATE raw.records SET payload='{"private":"secret"}' WHERE source_id='ORD000001'
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir, record=True)
        self.assertEqual((report["checkpoint_status"], report["snapshot_status"]), ("PASS", "DRIFT"))
        self.assertNotIn("secret", json.dumps(report))
        self.assertEqual({i["code"] for i in report["history_issues"]}, {
            "ITEM_RUN_MISMATCH", "ITEM_OWNER_RUN_MISMATCH", "RAW_AFTER_PUBLICATION", "RAW_PAYLOAD_MISMATCH",
        })
        with psycopg.connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT coverage->>'history', passed FROM ops.reconciliation_runs"
            ).fetchone(), ("FAIL", False))

    def test_missing_pre_migration_observation_is_unknown(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        with psycopg.connect(self.db_url) as conn:
            conn.execute("UPDATE raw.records SET source_id=' ORD000001 ' WHERE source_id='ORD000001'")
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, full=True, upper_override=NEXT_TIME)
        self.assertEqual((replay.new_raw_versions, replay.orders_published), (1, 0))
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                UPDATE raw.schema_migrations SET applied_at=clock_timestamp() WHERE version=4;
                DELETE FROM raw.records WHERE btrim(source_id)='ORD000001'
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertEqual(report["history_issues"][0]["code"], "UNVERIFIED_LEGACY")
        self.assertEqual((report["checkpoint_status"], report["history_status"]), ("PASS", "UNKNOWN"))
        self.assertEqual(report["snapshot_status"], "UNKNOWN")
        self.assertFalse(report["passed"])

    def test_history_requires_proof_without_granting_raw_to_bi(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        reader = make_conninfo(self.db_url, options="-c role=hub_checker")
        self.assertTrue(run_check(reader, data_dir=self.tmp_dir, require_current=True)["passed"])
        with psycopg.connect(reader) as conn:
            self.assertEqual(conn.execute("SELECT current_user").fetchone(), ("hub_checker",))
            self.assertFalse(conn.execute("SELECT has_table_privilege('stg.orders','UPDATE')").fetchone()[0])
        with psycopg.connect(self.db_url) as conn:
            conn.execute("REVOKE USAGE ON SCHEMA raw FROM hub_checker")
        partial_report = run_check(reader, data_dir=self.tmp_dir)
        self.assertTrue(partial_report["passed"])
        self.assertEqual(partial_report["checkpoint_status"], "PASS")
        self.assertEqual(partial_report["history_status"], "UNKNOWN")
        self.assertEqual(partial_report["snapshot_status"], "UNKNOWN")
        self.assertIn("privileges", partial_report["history_note"])
        self.assertFalse(run_check(reader, data_dir=self.tmp_dir, require_current=True)["passed"])
        with psycopg.connect(reader) as conn:
            self.assertFalse(conn.execute("SELECT has_schema_privilege('raw','USAGE')").fetchone()[0])
        with psycopg.connect(self.db_url) as conn:
            init_schema(conn)

        # A legacy observation at an older key cannot prove a conflict or reserve it.
        path = self.tmp_dir / "refunds.csv"
        original = path.read_text(encoding="utf-8")
        old = original.splitlines()[1].replace("05:05:00Z", "05:04:00Z")
        path.write_text(original + old + "\n", encoding="utf-8")
        with psycopg.connect(self.db_url) as conn:
            conn.execute("""
                WITH observed AS (
                    INSERT INTO raw.records(source_type, source_id, source_updated_at, payload_hash, payload,
                                            first_seen_run_id)
                    VALUES ('refund', ' REF000001 ', '2026-10-02 05:04:00+00', 'unknown', '{}', 1) RETURNING id
                )
                INSERT INTO raw.unverified_legacy SELECT id FROM observed
            """)
        report = run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)
        self.assertFalse(report["passed"])
        self.assertEqual((report["checkpoint_status"], report["snapshot_status"]), ("PASS", "UNKNOWN"))
        self.assertEqual(report["history_status"], "UNKNOWN")
        self.assertEqual(report["history_issues"][0]["code"], "UNVERIFIED_LEGACY")
        self.assertIsNone(report["history_issues"][0]["published_run_id"])
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            replay = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        self.assertEqual(replay.refunds_published, 0)
        path.write_text(original, encoding="utf-8")
        self.assertTrue(run_check(self.db_url, data_dir=self.tmp_dir, require_current=True)["passed"])

    def test_strict_snapshot_needs_both_sources_and_default_is_read_only(self) -> None:
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        readonly = make_conninfo(self.db_url, options="-c default_transaction_read_only=on")
        self.assertTrue(run_check(readonly, data_dir=self.tmp_dir)["passed"])
        self.assertEqual(run_check(readonly)["history_status"], "SKIP")
        for name, expected in (("orders.json", "PASS"), ("refunds.csv", "SKIP")):
            (self.tmp_dir / name).unlink()
            default = run_check(readonly, data_dir=self.tmp_dir)
            self.assertTrue(default["passed"])
            self.assertEqual(default["history_status"], expected)
            code, output = self._check_cli("--require-current", "--json")
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output)["snapshot_status"], "UNKNOWN")

    def test_record_uses_original_run_and_reports_audit_failure(self) -> None:
        connect = psycopg.connect
        with _ApiServerContext(self.tmp_dir / "orders.json") as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)

            def advance_before_audit(*args, **kwargs):
                if "row_factory" not in kwargs:
                    with patch("psycopg.connect", connect):
                        run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
                return connect(*args, **kwargs)

            with patch("psycopg.connect", side_effect=advance_before_audit):
                recorded = run_check(self.db_url, data_dir=self.tmp_dir, record=True)
        with connect(self.db_url) as conn:
            self.assertEqual(conn.execute(
                "SELECT run_id, coverage->>'history' FROM ops.reconciliation_runs WHERE check_id=%s",
                (recorded["check_id"],)
            ).fetchone(), (first.run_id, "PASS"))
            self.assertEqual(conn.execute("SELECT run_id FROM ops.checkpoints").fetchone(), (first.run_id + 1,))

        readonly = make_conninfo(self.db_url, options="-c default_transaction_read_only=on")
        failed = run_check(readonly, data_dir=self.tmp_dir, record=True)
        self.assertFalse(failed["passed"])
        self.assertNotIn("check_id", failed)
        self.assertIn("RECORD_ERROR", failed["reconciliation_errors"][0])
        self.assertEqual(failed["snapshot_status"], "CURRENT")
        with connect(self.db_url) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM ops.reconciliation_runs").fetchone(), (1,))

    def test_changes_at_lookback_start_and_missing_refund_suggest_incremental_sync(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        order = json.loads(path.read_text(encoding="utf-8"))[0]
        order["updated_at"] = "2026-10-03T00:00:00Z"
        path.write_text(json.dumps([order]), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        refunds.write_text(refunds.read_text(encoding="utf-8").replace("REF000001", "NEW"), encoding="utf-8")
        report = run_check(self.db_url, data_dir=self.tmp_dir, changes_only=True)
        self.assertFalse(report["passed"])
        self.assertEqual(report["snapshot_status"], "UNKNOWN")
        self.assertEqual(report["differences"], [
            {"source": "orders", "id": "ORD000001", "reason": "hash_mismatch", "action": "sync"},
            {"source": "refunds", "id": "NEW", "reason": "missing", "action": "sync"},
        ])

    def test_replaced_snapshot_and_stale_updates_need_source_evidence(self) -> None:
        path = self.tmp_dir / "orders.json"
        with _ApiServerContext(path) as api:
            run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
        orders = json.loads(path.read_text(encoding="utf-8"))
        orders[0]["updated_at"] = BASE_TIME.isoformat()
        path.write_text(json.dumps(orders), encoding="utf-8")
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["source_counts"]["orders"]["pending"], 1)
        self.assertEqual(report["source_counts"]["orders"]["unverifiable"], 1)
        self.assertEqual(report["checkpoint_status"], "UNKNOWN")
        self.assertEqual(report["coverage"]["reference totals"], "SKIP")
        orders[0]["updated_at"] = "2026-09-30T10:04:00Z"
        path.write_text(json.dumps(orders), encoding="utf-8")
        report = run_check(self.db_url, data_dir=self.tmp_dir)
        self.assertEqual(report["source_counts"]["orders"]["hash_mismatch"], 1)
        self.assertIn("newer updated_at", report["differences"][0]["action"])

    def test_upper_boundary_is_published_on_next_run(self) -> None:
        orders = self.tmp_dir / "orders.json"
        payload = json.loads(orders.read_text(encoding="utf-8"))
        payload[0]["updated_at"] = "2026-10-05T00:00:00Z"
        orders.write_text(json.dumps(payload), encoding="utf-8")
        refunds = self.tmp_dir / "refunds.csv"
        content = refunds.read_text(encoding="utf-8").replace("2026-10-02T05:05:00Z", "2026-10-05T00:00:00Z")
        refunds.write_text(content, encoding="utf-8")
        with refunds.open(encoding="utf-8") as fh:
            manifest = build_manifest(payload, list(csv.DictReader(fh)))
        (self.tmp_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        with _ApiServerContext(orders) as api:
            first = run_sync(self.db_url, api.base_url, self.tmp_dir, upper_override=BASE_TIME)
            self.assertEqual((first.orders_published, first.refunds_published), (2, 0))
            report = run_check(self.db_url, data_dir=self.tmp_dir)
            self.assertTrue(report["passed"], report["reconciliation_errors"])
            self.assertEqual(report["window_upper"], BASE_TIME.isoformat())
            self.assertEqual(report["db_totals"]["net_sales_cents"], 3000)
            self.assertEqual(report["coverage"]["manifest.json"], "PASS")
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
            self.assertEqual(check1["coverage"]["manifest.json"], "SKIP")
            self.assertEqual(check1["coverage"]["mart.daily_sales"], "PASS")
            self.assertEqual(check1["db_totals"]["paid_orders"], 3)
            self.assertEqual(check1["db_totals"]["total_merchandise_cents"], 4800)
            self.assertEqual(check1["db_totals"]["total_succeeded_refund_cents"], 600)
            self.assertEqual(check1["db_totals"]["net_sales_cents"], 4200)

            with psycopg.connect(self.db_url, row_factory=dict_row) as conn:
                with conn.cursor() as cur:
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
            with psycopg.connect(self.db_url) as conn:
                event = conn.execute(
                    "SELECT event_net_sales_cents FROM mart.daily_sales WHERE event_date_vn='2026-10-03'"
                ).fetchone()
                cohort = conn.execute(
                    """SELECT known_refunds_cents, cohort_net_sales_cents, post_refund_aov_cents, refunded_order_rate
                       FROM mart.daily_order_cohorts WHERE paid_date_vn='2026-10-01' AND channel='web'"""
                ).fetchone()
                self.assertEqual(event, (-400,))
                self.assertEqual(cohort, (400, 600, 600, 1))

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
            self.assertTrue(check_after_fail["passed"])
            self.assertEqual(check_after_fail["run_id"], res3.run_id)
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
