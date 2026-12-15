"""CLI entrypoint for commerce_hub."""

from __future__ import annotations

import argparse
import csv
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from commerce_hub.generate import append_late_refunds, generate_dataset
from commerce_hub.mock_api import serve_forever


def _default_db_url() -> str:
    return os.environ.get("DATABASE_URL", "postgresql://hub_admin:hub_admin_password@localhost:5432/commerce")


def _default_api_url() -> str:
    return os.environ.get("API_BASE_URL", "http://localhost:8080")


def _default_data_dir() -> Path:
    return Path(os.environ.get("DATA_DIR", "data"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="commerce_hub", description="Commerce Data Hub CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate synthetic orders.json, refunds.csv, and manifest.json")
    p_gen.add_argument("--data-dir", type=Path, default=_default_data_dir())
    p_gen.add_argument("--orders", type=int, default=10_000)
    p_gen.add_argument("--seed", type=int, default=20261213)

    p_late = sub.add_parser("add-late-refunds", help="Append late-arriving refunds to refunds.csv")
    p_late.add_argument("--data-dir", type=Path, default=_default_data_dir())
    p_late.add_argument("--count", type=int, default=5)
    p_late.add_argument("--seed", type=int, default=9999)

    p_api = sub.add_parser("serve-api", help="Run the mock Orders API server")
    p_api.add_argument("--host", default="0.0.0.0")
    p_api.add_argument("--port", type=int, default=8080)
    p_api.add_argument("--data-dir", type=Path, default=_default_data_dir())

    p_sync = sub.add_parser("sync", help="Run the ETL pipeline sync")
    p_sync.add_argument("--full", action="store_true", help="Ignore checkpoint and extract from epoch")
    p_sync.add_argument("--database-url", default=_default_db_url())
    p_sync.add_argument("--api-url", default=_default_api_url())
    p_sync.add_argument("--data-dir", type=Path, default=_default_data_dir())
    p_sync.add_argument("--refunds-csv", type=Path, default=None)
    p_sync.add_argument("--json", action="store_true", help="Emit one JSON result")

    p_check = sub.add_parser("check", help="Check SQL and reconcile published KPIs against available source files")
    p_check.add_argument("--database-url", default=_default_db_url())
    p_check.add_argument("--data-dir", type=Path, default=_default_data_dir())
    p_check.add_argument("--json", action="store_true", help="Emit one JSON report, including differences")
    p_check.add_argument("--record", action="store_true", help="Append the summary to ops.reconciliation_runs")
    p_check.add_argument("--require-current", action="store_true", help="Require a complete, current source snapshot")
    mode = p_check.add_mutually_exclusive_group()
    mode.add_argument("--changes", action="store_true", help="Compare supplied IDs only, not a complete snapshot")
    mode.add_argument("--sql-only", action="store_true", help="Run database checks without reading local files")
    mode.add_argument(
        "--acceptance", action="store_true", help="Require a complete manifest and both sources for 10,000 orders"
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command in ("generate", "add-late-refunds"):
        try:
            if args.command == "generate":
                manifest = generate_dataset(args.data_dir, num_orders=args.orders, seed=args.seed)
                print(json.dumps(manifest, indent=2))
            else:
                added = append_late_refunds(args.data_dir, count=args.count, seed=args.seed)
                print(f"Appended {len(added)} late refunds to {args.data_dir / 'refunds.csv'}")
        except (OSError, ValueError, csv.Error) as exc:
            print(f"{args.command} failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.command == "serve-api":
        serve_forever(args.host, args.port, args.data_dir)
        return 0

    if args.command == "sync":
        from commerce_hub.pipeline import PipelineFailureError, run_sync

        try:
            res = run_sync(
                args.database_url,
                args.api_url,
                args.data_dir,
                full=args.full,
                refunds_csv_path=args.refunds_csv,
            )
            if args.json:
                result = asdict(res)
                result["window_lower"] = res.window_lower.isoformat()
                result["window_upper"] = res.window_upper.isoformat()
                print(json.dumps(result))
                return 0
            print(
                f"Sync run_id={res.run_id} status={res.status} "
                f"fetched(orders={res.orders_fetched}, refunds={res.refunds_fetched}) "
                f"new_raw={res.new_raw_versions} "
                f"published(orders={res.orders_published}, refunds={res.refunds_published}) "
                f"refunds_pending={res.refunds_pending}"
            )
            return 0
        except PipelineFailureError as exc:
            if args.json:
                print(json.dumps({"status": "failed", "error": str(exc)}))
            else:
                print(f"Sync FAILED: {exc}", file=sys.stderr)
            return 1

    if args.command == "check":
        from psycopg.errors import InsufficientPrivilege

        from commerce_hub.pipeline import run_check

        if args.require_current and (args.sql_only or args.changes):
            parser.error("--require-current cannot be used with --changes or --sql-only")
        try:
            report = run_check(
                args.database_url,
                data_dir=None if args.sql_only else args.data_dir,
                acceptance=args.acceptance,
                changes_only=args.changes,
                require_current=args.require_current,
                record=args.record,
            )
        except InsufficientPrivilege:
            message = "Check requires hub_checker access. Use the pipeline account for --record."
            if args.json:
                print(json.dumps({"passed": False, "error": message}))
            else:
                print(message, file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(report))
            return 0 if report["passed"] else 1
        if report["run_id"] is not None:
            print(f"Published run_id={report['run_id']} upper={report['window_upper']} (exclusive)")
        print(f"Checked at {report['checked_at']} scope={report['scope']} "
              f"checkpoint={report['checkpoint_status']} snapshot={report['snapshot_status']}")
        if "check_id" in report:
            print(f"Recorded check_id={report['check_id']}")
        if report["history_note"]:
            print(report["history_note"])
        if report["history_issue_count"] > len(report["history_issues"]):
            print(f"History issues: {report['history_issue_count']} (showing {len(report['history_issues'])})")
        for issue in report["history_issues"]:
            if issue["code"] == "UNVERIFIED_LEGACY":
                print(f"Unverified legacy {issue['source']} {issue['id']} at {issue['updated_at']}")
        for name, counts in report["source_counts"].items():
            # The error section already prints the code, field and escaped order ID.
            details = " ".join(
                f"{key}={value}" for key, value in (counts or {}).items() if isinstance(value, int)
            ) or "unknown"
            print(f"{name}: {details}")
        if report["snapshot_status"] == "PENDING":
            print("Run sync once the cutoff exceeds the pending timestamps, then repeat check.")
        for diff in report["differences"]:
            print(f"{diff['source']} {diff['id']} {diff['reason']} -> {diff['action']}")
        for c in report["checks"]:
            mark = "PASS" if c["passed"] else "FAIL"
            print(f"[{mark}] {c['check_name']} (failed_count={c['failed_count']})")
        for name, status in report["coverage"].items():
            print(f"[{status}] {name}")
        if report["reconciliation_errors"]:
            print("Reconciliation errors:")
            for err in report["reconciliation_errors"]:
                print(f"  - {err}")
        print(f"DB totals: {json.dumps(report['db_totals'])}")
        return 0 if report["passed"] else 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
