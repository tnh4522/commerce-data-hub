"""Time three sync cycles in a disposable Compose project. See docs/BENCHMARK.md."""

import csv
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from statistics import median
from uuid import uuid4


EXPECTED = {
    # Orders and refunds fetched, new raw versions, orders and refunds published.
    "full": (10000, 903, 10903, 10000, 903),
    "rerun": (0, 903, 0, 0, 0),
    "late": (0, 908, 5, 0, 5),
}

# The inner timer excludes imports. The outer timer includes Compose and container startup.
CONNECT = """
import os
import sys
from psycopg.conninfo import make_conninfo

url = make_conninfo(os.environ["DATABASE_URL"], dbname=sys.argv[1])
"""
SYNC = CONNECT + """
import json
import time
from pathlib import Path
from commerce_hub.pipeline import run_sync

started = time.perf_counter()
run = run_sync(url, os.environ["API_BASE_URL"], Path("/app/data"), full=sys.argv[2] == "full")
elapsed = time.perf_counter() - started
print(json.dumps({
    "pipeline_s": round(elapsed, 3),
    "orders_fetched": run.orders_fetched,
    "refunds_fetched": run.refunds_fetched,
    "new_raw": run.new_raw_versions,
    "orders_published": run.orders_published,
    "refunds_published": run.refunds_published,
}))
"""
CHECK = CONNECT + """
from commerce_hub.__main__ import main

os.environ["DATABASE_URL"] = url
sys.exit(main(["check", "--acceptance", "--require-current", "--json"]))
"""


def compose(*args):
    result = subprocess.run(["docker", "compose", *args], stdout=subprocess.PIPE, text=True)
    if result.returncode:
        sys.exit(result.stdout or "Compose command failed")
    return result.stdout.strip()


def trial_rows(trial, source):
    database = f"bench_{uuid4().hex[:12]}"
    compose("exec", "-T", "postgres", "createdb", "-U", "hub_admin", database)
    command = ["run", "--rm", "-T", "-v", f"{source}:/app/data:ro", "pipeline", "python", "-c"]
    for step, expected in EXPECTED.items():
        if step == "late":
            subprocess.run([
                sys.executable, "-m", "commerce_hub", "add-late-refunds",
                "--data-dir", str(source), "--count", "5", "--seed", "9999",
            ], check=True)
            # sync truncates upper to whole seconds and excludes equality.
            time.sleep(2)

        start = time.perf_counter()
        output = compose(*command, SYNC, database, step)
        wall = time.perf_counter() - start
        result = json.loads(output)

        report = json.loads(compose(*command, CHECK, database))
        totals = report["db_totals"]
        manifest = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
        if totals["net_sales_cents"] != manifest["net_sales_cents"]:
            sys.exit("The source has changes beyond the published cutoff. Repeat with synchronized clocks.")
        counts = (
            result["orders_fetched"], result["refunds_fetched"], result["new_raw"],
            result["orders_published"], result["refunds_published"],
        )
        if counts != expected:
            sys.exit(f"Unexpected counts for {step}: {counts}, expected {expected}")
        yield {"trial": trial, "step": step, "compose_s": round(wall, 3), **result,
               "net_sales_cents": totals["net_sales_cents"]}


def main():
    if not Path("data/manifest.json").is_file():
        sys.exit("Run from the checkout root after generating the seed data. See docs/BENCHMARK.md.")
    if Path("measurements.csv").exists():
        sys.exit("Move measurements.csv before starting another benchmark.")
    rows = []
    with Path("measurements.csv").open("x", newline="", encoding="utf-8") as output:
        writer = csv.writer(output, lineterminator="\n")
        for trial in range(1, 4):
            with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
                source = Path(folder).resolve()
                for name in ("orders.json", "refunds.csv", "manifest.json"):
                    shutil.copyfile(Path("data") / name, source / name)
                for row in trial_rows(trial, source):
                    if not rows:
                        writer.writerow(row.keys())
                    writer.writerow(row.values())
                    output.flush()
                    rows.append(row)
                    print(row, flush=True)

    for step in EXPECTED:
        for metric in ("pipeline_s", "compose_s"):
            times = [row[metric] for row in rows if row["step"] == step]
            print(f"{step} {metric}: median {median(times):.3f}, range {min(times):.3f}-{max(times):.3f}")


if __name__ == "__main__":
    main()
