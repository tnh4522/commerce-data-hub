"""Direct login checks shared by the database suite and the restore rehearsal."""

import os
from pathlib import Path

import psycopg
from psycopg.conninfo import make_conninfo


def reader_url(url: str) -> str:
    return make_conninfo(url, user="hub_reader", password=os.environ.get("READER_PASSWORD", "hub_reader_password"))


def verify_reader(url: str) -> None:
    with psycopg.connect(reader_url(url)) as reader:
        if reader.execute("SELECT current_user").fetchone() != ("hub_reader",):
            raise AssertionError("Unexpected dashboard role")
        readable = reader.execute("""
            SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname IN ('mart', 'ops', 'stg', 'raw') AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
              AND has_any_column_privilege(c.oid, 'SELECT')
        """).fetchall()
        allowed = {"bi_daily_sales", "bi_daily_order_cohorts", "bi_product_sales", "bi_operations", "bi_reconciliation"}
        if set(readable) != {("mart", name) for name in allowed}:
            raise AssertionError("Unexpected dashboard read permissions")
        files = sorted((Path(__file__).resolve().parents[1] / "dashboard").glob("*.sql"))
        if len(files) != 6:
            raise AssertionError("Expected six dashboard queries")
        for path in files:
            if reader.execute(path.read_text(encoding="utf-8")).fetchone() is None:
                raise AssertionError(f"No results for {path.name}")
        for statement in (
            "SELECT customer_id FROM stg.orders LIMIT 0",
            "SELECT payload FROM raw.records LIMIT 0",
            "SELECT raw_payload, error_message FROM ops.quarantine LIMIT 0",
            "SELECT error_message FROM ops.pipeline_runs LIMIT 0",
            "SELECT source_counts FROM ops.reconciliation_runs LIMIT 0",
            "SELECT issue FROM ops.publication_guard LIMIT 0",
            "SELECT * FROM mart.order_metrics LIMIT 0",
            "UPDATE stg.orders SET status=status WHERE false",
            "CREATE TABLE mart.reader_probe (id int)",
        ):
            try:
                with reader.transaction(force_rollback=True):
                    reader.execute(statement)
            except psycopg.errors.InsufficientPrivilege:
                continue
            raise AssertionError(f"Unexpected dashboard permission for {statement}")
