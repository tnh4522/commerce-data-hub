# Commerce Data Hub & Sales Dashboard

An integrated data pipeline (Orders API + Refunds CSV -> PostgreSQL 17 -> Metabase) featuring raw version history (`raw`), data-contract normalization and validation, atomic staging publication (`stg`), 14 SQL quality checks (`ops`), and reporting layers that separate **Event-Day** and **Paid-Order Cohort** views (`mart`).

**[Milestone 20 demo video, 53 seconds (MP4)](docs/demo/commerce-data-hub.mp4)** · [Three Metabase pages and case study](docs/CASE_STUDY_EN.md) · [Benchmark results and reproduction](docs/BENCHMARK.md)

With 10,000 synthetic orders, rerunning the same source produces **0 new raw versions**. Five late refunds reduce net sales by **USD 198.50**. When a subsequent batch is rejected, the dashboard continues to display numbers from the most recent successful publication.

Before running `sync` on an existing database, [back up and test the accepted-history upgrade](docs/ACCEPTED_HISTORY.md). The first sync automatically applies migration 004. From then on, the pipeline detects conflicts against published versions and preserves item ownership even for line items removed from an order.

## Source Code Structure

1. `commerce_hub/generate.py`: Synthetic dataset generator (10,000 orders, `web`/`marketplace` channels, `USD`), `refunds.csv`, `manifest.json`, and a utility for appending late refunds.
2. `commerce_hub/core.py`: Data contract, UTC/cents normalization, version-conflict detection, and an independent Python reconciliation calculator.
3. `commerce_hub/mock_api.py` & `commerce_hub/http_client.py`: Mock Orders API (immutable snapshot validation, keyset pagination on `(updated_at, order_id)`) and an HTTP client with bounded retries (up to 4 attempts with exponential backoff + jitter, respecting `Retry-After`).
4. `sql/001_schema.sql` defines the schemas and constraints. [SQL 007](sql/007_dashboard_access.sql) restricts `hub_reader` to five aggregate views and grants separate reconciliation read access to `hub_checker`.
5. `commerce_hub/pipeline.py`: Advisory lock, inserting into `raw.records` without overwriting `first_seen_run_id`, validation, and atomic publication in one transaction alongside `ops.checkpoints`.
6. `sql/002_marts.sql` & `sql/003_quality_checks.sql`: Aggregate views that prevent amount duplication and 14 SQL data-quality checks.
7. `dashboard/` contains 6 SQL queries and a [dashboard provisioning script](dashboard/provision.py) creating 14 cards across 3 Metabase tabs.
8. `fixtures/` & `scenarios/`: A 3-order hand-check fixture and failure scenarios (`over_refund.csv`, `orphan_refund.csv`, `version_conflict_orders.json`).
9. `tests/` contains business-logic, HTTP, generator, and file-safety unit tests, plus PostgreSQL integration tests and a reset-guard check.

## Isolated Demo on PowerShell 7

From the repository root, use Docker Compose with `!reset` and `!override` support. The command below runs automatically even when ports 5432, 8080, and 3000 are already in use.

```powershell
pwsh -NoProfile -File ./scripts/demo.ps1
```

Add `-Recovery` to run the [backup and restore rehearsal](docs/RECOVERY.md) after the service-restart step. The script tests a corrupted backup, restores both databases and the source files into a second project, and verifies history, cent totals, and all 14 cards via the API. This mode runs non-interactively and cannot be combined with `-Interactive`.

The [script](scripts/demo.ps1) creates a temporary directory, configuration from `.env.example`, sample data, an isolated Compose project name, and dedicated volumes. PostgreSQL and the mock API communicate only on an internal network. Docker publishes the Metabase port on `127.0.0.1`. Python runs inside a container. Default mode creates a disposable admin account on a fresh Metabase instance and runs the [API test suite](tests/metabase_demo.py) through `hub_reader`. The script provisions the dashboard twice, checks all three channel options and an empty date range on the 3-order fixture, and then checks the same dashboard against 10,000 orders.

After loading, rerunning, and adding 5 refunds, the invalid batch in run 4 must preserve run 3 with the same `upper` cutoff and 86,250,150 cents. Restoring the valid CSV publishes run 5. The script stops and restarts the services and re-queries the dashboard without reprovisioning. See the [handoff and recovery guide](docs/METABASE_HANDOFF.md). The Metabase test runs on demand to keep the two PR CI jobs lightweight.

Add `-Interactive` for manual mode, pausing after each step so you can inspect the dashboard. This mode skips the automated API checks. Wait for Metabase to start at the printed URL, create a temporary admin account, and follow the prompts to provision the dashboard. On completion or failure, the script cleans up the created project, including temporary Metabase data. If forcefully terminated, inspect the `hubdemo…` project name and path printed on the first line. Only inside that temporary directory, verify the project with `docker compose -p <name> -f docker-compose.yml -f scripts/benchmark.compose.yml -f demo.yml ps` before replacing `ps` with `--profile tools down --volumes --rmi local`. Do not run cleanup commands from the main working directory.

## Quickstart on a Clean Machine

Use Python 3.12 and Docker Compose in a fresh checkout with a dedicated Compose project name and free ports 5432, 8080, and 3000. The commands below create `.env` and write sample data into `data/`. If you already have your own configuration or data, keep them intact and use a separate directory for the demo.

Compose exposes the three ports only on `127.0.0.1` by default. Values in `.env.example` are intended for the local demo. The [Docker build allowlist](.dockerignore) excludes generated data, `.env`, backups, and logs from the build context.

### 1. Generate 10,000 Synthetic Orders

```bash
python -m commerce_hub generate --data-dir data --orders 10000 --seed 20261213
```

`generate` refuses to run if any of the three target files (`orders.json`, `refunds.csv`, `manifest.json`) already exist. You can pass `--data-dir data-new` to create another dataset. Manual Compose runs still read `./data`. The generator re-checks staged temporary files and uses hard links to prevent overwriting even if a competing file appears mid-run. Use a filesystem that supports hard links.

### 2. Start PostgreSQL 17, Mock API, and Metabase

```bash
python -c "from pathlib import Path; Path('.env').open('xb').write(Path('.env.example').read_bytes())"
```

Set `READER_PASSWORD` in `.env` before initializing a new PostgreSQL volume. Compose uses this value to create the `hub_reader` role and configure the Metabase connection.

**Upgrading from milestone 19 or earlier.** Read the [BI role cutover guide](docs/METABASE_HANDOFF.md#bi-role-cutover) before the first sync. `sync` applies SQL 007 and revokes legacy privileges. Existing saved SQL cards must be refreshed via `dashboard/provision.py` in the same cutover window. Use the pipeline role or a role granted `hub_checker` to run `check`. Only the pipeline role can record results with `--record`.

```bash
docker compose up -d --build --wait postgres mock-api
```

*(Optional: also start the Metabase UI on port `3000`)*

```bash
docker compose up -d metabase
```

### 3. Run Initial Sync and Reconciliation

```bash
docker compose run --rm --build pipeline python -m commerce_hub sync --full
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

| Command | Check scope |
|---|---|
| `check --acceptance` | Accepts the published 10,000-order dataset. Requires `orders.json`, `refunds.csv`, `manifest.json`, and all fields written by the generator into the manifest. |
| `check` | Runs all 14 SQL checks and diagnoses mismatched IDs. By default treats the source file pair as a full snapshot to reconcile the manifest and marts. |
| `check --changes` | Reconciles only IDs present in delta files. Overall source status is reported as `UNKNOWN`. |
| `check --json` | Emits machine-readable output. `sync` also supports `--json`. |
| `check --require-current` | Requires both sources, verified history, and a `CURRENT` snapshot. Can be combined with `--acceptance`. Cannot be combined with `--changes` or `--sql-only`. |
| `check --record` | Appends a summary row to `ops.reconciliation_runs` after checking. Requires write access and migration 005. |
| `check --sql-only` | Runs SQL checks and reads aggregate totals inside PostgreSQL, skipping local source files. |

With `--data-dir`, point to a stable copy of the sources used for the sync under inspection. The command verifies all eligible versions against accepted history before comparing the latest eligible version to staging and checking amounts by Vietnam date, channel, currency, and SKU. Inspect `history_status` and `history_issues` in the JSON output when KPIs match but history conflicts exist. A reconciliation session without raw read privileges reports `UNKNOWN`. BI accounts may only query aggregate views; use the pipeline role or `hub_checker` for acceptance verification.

The command reads the checkpoint and reporting views within a single read-only transaction. `upper` belongs to the latest successful publishing `run_id`. Only versions with `updated_at < upper` are included in reports. The manifest describes the entire source files, including rows pending for a future run. See [KPI definitions](docs/KPI_DEFINITIONS.md).

If you see `checkpoint=PASS snapshot=PENDING`, wait until the cutoff passes the pending record timestamps and rerun `sync`. For orders missed outside the 48-hour window, run `sync --full` after verifying the source. See [reading results, backfilling, and inspecting reconciliation history](docs/RECONCILIATION.md).

To track each step on the dashboard, [set up Metabase](#metabase-dashboard-setup) right after the initial load, keep the default filters, and refresh the page after each run.

### 4. Verify Idempotency and Late-Arriving Refunds

Rerun `sync` — order/refund counts and totals remain unchanged (`new_raw=0`):

```bash
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Append late refunds and run an incremental sync:

```bash
python -m commerce_hub add-late-refunds --data-dir data --count 5 --seed 9999
python -c "import time; time.sleep(2)"
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Wait two seconds so `upper` advances past the refund write second. Verify `published(orders=0, refunds=5)` and `"net_sales_cents": 86250150` in the output. If you see `new_raw=5` with nothing published yet, check host and container clocks and rerun only `sync` and `check --acceptance`. Do not append another 5 rows.

### 5. Test the Invalid-Data Scenario (Quarantine & Rollback)

```bash
docker compose run --rm pipeline python -m commerce_hub sync --refunds-csv /app/scenarios/over_refund.csv
```

This command exits with code 1, logs the error to `ops.quarantine`, and marks the attempt `failed` in `ops.pipeline_runs`. With seed `20261213`, order `ORD000001` is pending payment, so the pipeline rejects the refund before the amount check. On the 3-order fixture, the same file triggers an over-refund error.

Run the next command separately and compare `Published run_id` and `upper` with step 4. Both must stay unchanged. On a fresh database following the demo sequence, run 4 fails and run 3 remains the published run.

```bash
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

### 6. Recover After a Failed Sync

In the demo, the invalid CSV path overrides only that single invocation. Omit `--refunds-csv` to resume using the verified file. On real sources, verify the upstream fix before rerunning.

```bash
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Confirm `run_id=5`, `snapshot=CURRENT`, and net sales remaining at 86,250,150 cents. The run 4 failure remains in the run history.

**When a file write is interrupted.** `add-late-refunds` validates the metrics in the old and new manifests before replacing the CSV and then replacing the manifest. Those are two separate operations. If the second step fails, the tool restores the prior CSV. While `.commerce-hub-write` exists, subsequent writes and CSV reads refuse to run.

1. Confirm no writer process is still running, pause syncs, and back up the entire directory including hidden files.
2. If both prior files in `.commerce-hub-write/previous/` are intact, copy them along with the original `orders.json` into an empty directory for verification. If initial generation was interrupted or backups are incomplete, generate a fresh dataset in a new directory or restore from a known backup. Never mix a CSV and manifest from different runs.
3. Only put the reconciled dataset back into service after resolving the interrupted write directory. If the orders snapshot changed, restart the mock API. Run `sync` followed by `check --acceptance` for the 10,000-order set. Check existing refund IDs before re-appending to avoid duplicates.

**Validating the order snapshot before pagination.** The mock API reads the full `data/orders.json` file once at startup. Each `order_id` may appear only once as a current row in the file, even if rows belong to different sync windows. The API sorts and the client verifies ordering by `(updated_at normalized to UTC, order_id stripped of leading/trailing whitespace)`. Timestamps must include a timezone offset. Key normalization preserves the raw payload for hashing.

If the file is missing, both `/health` and `/orders` return HTTP 503. If the snapshot violates the rules below, `/health` returns 503 and `/orders` returns 422 on the first page. Run `curl -i http://localhost:8080/health` to inspect `code`, `field`, and `order_id` (which may be `null`).

| Snapshot error code | Cause |
|---|---|
| `INVALID_SNAPSHOT` | Malformed JSON, invalid array or row shape, non-string/empty ID, or invalid `updated_at`. |
| `DUPLICATE_ORDER_ID` | Duplicate ID with identical content or with two different update timestamps. |
| `VERSION_CONFLICT` | Same ID and same UTC timestamp with different raw payload hashes. |

Starting the mock API alone does not create a sync run. If `sync` created a run and received HTTP 422 as above, inspect the error code in `ops.quarantine`. Quarantine the bad file, reconcile with the upstream source to keep exactly one current row per ID, and run `docker compose restart mock-api`. Once `/health` returns 200, run `sync` and `check`. Use `sync --full` if you need to reread orders older than the 48-hour lookback window. Against an external API, the client checks every page received; detecting rows omitted by a provider requires an independent row count or snapshot proof from the source.

Every sync rereads `refunds.csv`. The file must have the exact eight columns shown in the [sample CSV](fixtures/three_orders_refunds.csv), each appearing once. A header-only CSV and an empty `[]` orders snapshot are both valid. If the CSV is missing or malformed, fix the source and rerun `sync`.

**Before upgrading an existing volume**, use a read-only session with the pipeline role to count orders violating timestamp ordering. The command below uses the default Compose configuration.

```bash
docker compose exec -T -e PGOPTIONS="-c default_transaction_read_only=on" postgres psql -X -U hub_admin -d commerce -c "SELECT COUNT(*) AS bad_timestamps FROM stg.orders WHERE updated_at < created_at OR updated_at < paid_at"
```

If any rows violate the rule, reconcile with the source and request corrected payloads with a newer `updated_at`. Paid orders require `created_at <= paid_at <= updated_at`. The pipeline does not rewrite timestamps or alter constraints on legacy tables automatically.

| Sync error code | Inspection and recovery |
|---|---|
| `PUBLICATION_ERROR` | Stop writes. Verify the [publication point](docs/RECONCILIATION.md#verifying-the-publication-point-before-backfilling) and a verified backup before backfilling. Both `sync` and `sync --full` halt before reading sources. |
| `WINDOW_ERROR` | Compare `upper` and `last_successful_upper` in logs and check system clocks before retrying. Both full and incremental runs reject backwards cutoffs. Rerunning within the same second is allowed. |
| `VALIDATION_ERROR` | Look up the ID and failing field in `ops.quarantine`. For example, fix `--5` in `amount_cents` against refund documentation and rerun. |
| `EXTRACT_ERROR` | Check the source and pagination. The API must return orders within `[lower, upper)`, strictly increasing by `(updated_at, order_id)` across pages. Every page must include a non-empty string `next_cursor`, or `null` on the final page. |
| `QUALITY_CONTRACT_ERROR` | Align the [SQL checks query](sql/003_quality_checks.sql) with the [v1 check registry](commerce_hub/quality.py). Both `sync` and `check` require all 14 distinct names, valid descriptions, and `passed` matching `failed_count = 0`. |
| `QUALITY_CHECK_FAILED` | The check contract is valid, but data failed a check. Inspect `check_name` and `failed_count` in `ops.quality_results` by `run_id`, fix the source, and rerun. |

Only one sync holds the writer advisory lock from before schema initialization until the connection closes. On failure, query `ops.pipeline_runs` and `ops.quarantine` by `run_id` for the stage, error code, and related records. Stored raw versions retain their `first_seen_run_id`. Staging and checkpoints change only on successful publication. If a process crashes mid-run, the next writer holding the lock marks any leftover `running` attempt as `failed` with code `INTERRUPTED`.

## Running the Test Suite (Unit + Integration DB)

The [GitHub Actions workflow](.github/workflows/tests.yml) runs two independent jobs per pull request. The unit job runs on Python 3.12. The integration job starts a fresh PostgreSQL 17 service, verifies the reset-guard failure path, runs the full sync lifecycle on the 3-order fixture, and checks 10,000-order acceptance. Connection errors fail the integration job.

The [test runner](tests/run_suite.py) discovers `test_*.py` modules under `tests/` and subdirectories. Modules needing PostgreSQL are named `test_integration*.py`; all other modules run in the unit job. The integration job always invokes `tests.check_reset_guard` separately before the integration modules.

**Dedicated test database.** The lifecycle suite inspects `current_database()` on the connection about to be reset. Only when the name is literally `commerce_test` does the test drop and recreate the four schemas (`mart`, `stg`, `raw`, `ops`). Use a dedicated `commerce_test` database. In CI, `commerce_ci` can create schemas in `commerce_test` and only read the sentinel table in the second database, `commerce_reset_probe`.

### Running Both CI Jobs Locally

From the repository root using Python 3.12, install dependencies and run unit tests:

```powershell
python -m pip install -r requirements.txt
python -m tests.run_suite unit
```

To run both the reset-guard check and the lifecycle tests, open a PowerShell session at the repository root and start a disposable PostgreSQL 17 container on local port 55432:

```powershell
$env:READER_PASSWORD = 'ci-reader'
docker run --rm --detach --name commerce-pr-db -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=local-bootstrap -e READER_PASSWORD postgres:17
docker exec commerce-pr-db pg_isready -h 127.0.0.1 -U postgres -d postgres
```

Once `pg_isready` returns `accepting connections`, run both initialization scripts in order on the fresh cluster. The suite logs in separately as `hub_reader` to test the six SQL queries and dashboard cards.

```powershell
docker cp docker/init-db.sql commerce-pr-db:/tmp/init-db.sql
docker exec commerce-pr-db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f /tmp/init-db.sql
docker cp tests/ci_databases.sql commerce-pr-db:/tmp/ci_databases.sql
docker exec commerce-pr-db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f /tmp/ci_databases.sql
$env:TEST_DATABASE_URL = 'postgresql://commerce_ci:ci-test@127.0.0.1:55432/commerce_test'
python -m tests.run_suite integration
```

Verify that all tests report `ok`, then stop the disposable container and close the PowerShell session:

```powershell
docker stop commerce-pr-db
```

When using the project Compose environment created in the quickstart, you can run both unit and lifecycle tests with the command below. The standalone `commerce_reset_probe` check uses the CI procedure above.

```bash
docker compose run --rm --build pipeline python -m unittest discover -s tests -v
```

## Metabase Dashboard Setup

Compose pins Metabase `v0.65.9.4`. Operational cards require [migration 005](sql/005_reconciliation.sql), the [publication guard view](sql/006_publication_guard.sql), and `ops.quality_checks_v1` created by `sync` from the [14 quality-check names](commerce_hub/quality.py). After a successful `sync` with the current image and `check --record`, run `docker compose up -d metabase`, open [Metabase](http://localhost:3000), and create the admin account if this is the first launch. You can skip adding a data source in the onboarding wizard.

```bash
docker compose run --rm --no-deps --build pipeline python dashboard/provision.py
```

Enter the Metabase admin email and password at the prompt. The script creates the **Commerce Hub (hub_reader)** database connection, verifies the active PostgreSQL role, and creates the collection and **Commerce Data Hub** dashboard. Open the printed `/dashboard/<id>` path at the Metabase URL above. Rerun the command to refresh queries, layout, and filters on the managed dashboard. If you want to customize cards manually, duplicate the dashboard first.

For an existing PostgreSQL volume, use the current `hub_reader` password from `.env`. To change it, run `docker compose exec postgres psql -U hub_admin -d commerce` with the matching admin role and database, execute `\password hub_reader`, and update `.env` plus the saved Metabase connection. The PostgreSQL init script runs only when creating a fresh volume.

| Page | Filters and interpretation |
|---|---|
| Sales Overview | Select an **Event date** range by Vietnam payment date or refund date. Cards display paid orders, merchandise sales, refunds, and net sales. Two charts compare sales by day and by channel. |
| Orders & Products | **Paid date** groups orders by original payment date. Post-refund AOV includes all known succeeded refunds. Units by SKU reflect gross units sold. |
| Data Operations | **Sync history** shows both window boundaries and fetched / published counts per source. **Publication** shows the latest published run and refunds waiting at sync time. **Reconciliation** shows check history and waiting row counts for that matching run and cutoff. `?` denotes an unknown count. |

Both business pages share the **Channel** filter (`all`, `web`, `marketplace`). Each page's date filter defaults to 2026-09-01 through 2026-11-30. On the [3-order fixture](docs/KPI_DEFINITIONS.md), net sales are USD 42, 22, and 20 respectively. Setting both ends of Event date to 2026-10-02 shows −USD 6. Resetting Channel to `all` and selecting Paid date 2026-09-30 shows a post-refund AOV of USD 12. An empty date range yields 0 orders and blank AOV cards. After an over-refund failure, **Latest attempt** displays `failed` while **Publication** continues pointing to the prior successful run.

## Additional Documentation

- [Project Completion Plan and Acceptance Criteria](docs/COMPLETION_PLAN.md)
- Detailed KPI definitions: [KPI_DEFINITIONS.md](docs/KPI_DEFINITIONS.md)
- Case study: [CASE_STUDY_EN.md](docs/CASE_STUDY_EN.md)
- Benchmark results and reproduction: [BENCHMARK.md](docs/BENCHMARK.md)

### Demo & Benchmark Assets (`docs/demo/`)

- [Milestone 20 Demo Video (53s MP4)](docs/demo/commerce-data-hub.mp4)
- [Sales Overview Screenshot](docs/demo/sales-overview.png) — 8,509 paid orders and USD 862,501.50 net sales after five late refunds
- [Orders & Products Screenshot](docs/demo/orders-products.png) — pre/post-refund AOV, refunded-order rate, and sales by SKU
- [Data Operations (Failure) Screenshot](docs/demo/data-operations.png) — run 4 failed with quarantined row while run 3 remains published
- [Data Operations (Recovered) Screenshot](docs/demo/recovered.png) — run 5 published with failed run 4 preserved in history
- [Benchmark Baseline Measurements (CSV)](docs/demo/baseline.csv)
- [Benchmark Demo Measurements (CSV)](docs/demo/measurements.csv)
