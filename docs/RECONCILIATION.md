# Checkpoint Reconciliation and Backfilling

Use an immutable copy of the source files throughout each check. PostgreSQL guarantees repeatable snapshot reads across queries, but it does not lock external files. Run from the repository root after building images and syncing:

```bash
docker compose run --rm -T pipeline python -m commerce_hub check
docker compose run --rm -T pipeline python -m commerce_hub check --json
```

Both commands are read-only. Output includes `run_id`, exclusive cutoff `window_upper`, check timestamp `checked_at`, and separate status fields for checkpoint KPIs, accepted publication history, and overall snapshot state. By default, exit code 0 indicates that every inspected portion passed. Automated jobs verifying that the warehouse has caught up with the sources should run with the pipeline role:

```bash
docker compose run --rm -T pipeline python -m commerce_hub check --require-current --json
```

`--require-current` exits with code 1 if any check fails or lacks sufficient evidence for `CURRENT`, including when pending rows remain. Combine with `--acceptance` to enforce the demo manifest and 10,000-order requirements. Combining `--require-current` with `--changes` or `--sql-only` is a CLI argument error (exit code 2).

| `checkpoint_status` | `snapshot_status` | Interpretation and next action |
|---|---|---|
| `PASS` | `CURRENT` | Eligible versions, staging detail fields, publication evidence, totals, and marts all match. Zero pending rows in the supplied snapshot. |
| `PASS` | `PENDING` | Consistent at the checkpoint. Rerun `sync` once the cutoff passes the pending timestamps. |
| `FAIL` | `DRIFT` | Inspect `differences`, `failed_checks`, and `reconciliation_errors` before backfilling. |
| `FAIL` | `UNKNOWN` | When `publication_issue` is present, pause writes and verify the publication point per the steps below. |
| `PASS` | `DRIFT` | Current KPIs match, but history conflicts or manifest mismatches exist. Inspect `history_issues` and `reconciliation_errors`. |
| `PASS` | `UNKNOWN` | KPIs match, but privileges or source files are insufficient to verify history. |
| `UNKNOWN` | `UNKNOWN` | Insufficient evidence for the full source. Inspect `scope` and `SKIP` entries; checked IDs may still report errors. |

### Verifying the Publication Point Before Backfilling

After acquiring the writer advisory lock and initializing schemas, both `sync` and `sync --full` query the [publication guard view](../sql/006_publication_guard.sql) before computing the extraction window. `check` reads the same view inside its read-only transaction, including under `--sql-only`. The [operational dashboard](METABASE_HANDOFF.md) also reads the published run from this view.

The checkpoint must point to the highest successful `run_id` sharing the same `window_upper`. Two successful runs may share the same upper bound, and a newer failed run does not invalidate an earlier successful publication. When no successful run exists, staging and accepted history are empty, and no checkpoint row exists yet, the pipeline may run an initial load even if raw records remain from an earlier failed attempt.

For every order and refund currently in staging, the guard verifies `published_run_id`, source timestamp, and payload hash against the latest accepted version for that ID. `updated_at` must be **strictly less than** the `window_upper` of the run that wrote that row. The guard checks stored hashes rather than re-comparing every line item column or every historical raw row.

| `publication_issue.code` | Evidence to inspect |
|---|---|
| `GUARD_UNAVAILABLE` | View missing during `check`. Verify schema migration version before continuing. |
| `MISSING_CHECKPOINT` | Published data or a successful run exists without a checkpoint row. |
| `INVALID_RUN`, `STALE_RUN` | Referenced run does not exist, did not succeed, or was superseded by a newer successful run. |
| `CUTOFF_MISMATCH` | Compare `checkpoint_upper` against `latest_upper`, even if `run_id` matches. |
| `STAGING_CUTOFF` | Compare `updated_at` against `published_upper` of the publishing run; equality violates the exclusive cutoff. |
| `STAGING_RUN`, `MISSING_VERSION` | Inspect the staging publishing run ID, run status, and corresponding row in accepted history. |
| `STAGING_TIMESTAMP`, `STAGING_HASH` | Compare ID, timestamp, and hash against accepted history for the same source and version. |

On guard failure, the writer records a failed attempt with an empty window, code `PUBLICATION_ERROR`, and diagnostics in `ops.quarantine` before calling the API or reading the CSV. `check` still runs the 14 SQL checks, exits with code 1, and leaves `run_id` and `window_upper` blank. Under `--record`, failure details appear in `coverage.publication_issue` and are not linked to the suspect checkpoint. The view returns one issue at a time, prioritizing checkpoint errors.

```sql
SELECT run_id, window_upper, issue FROM ops.publication_guard;
SELECT run_id, status, window_lower, window_upper, error_message
FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 10;
SELECT check_id, checked_at, coverage->'publication_issue' AS issue
FROM ops.reconciliation_runs WHERE coverage->>'publication' = 'FAIL'
ORDER BY check_id DESC LIMIT 10;
```

**Incident response**

1. Pause scheduled syncs and preserve source files, logs, checkpoints, and history tables for diagnosis. Never reset the checkpoint manually or edit staging timestamps to force agreement.
2. Compare against the last known good run and a [verified backup](RECOVERY.md). Restore onto a separate database, recheck the guard view, and run `check --require-current --json` against the source snapshot from that backup point. If errors persist, keep writes paused.
3. After verifying the publication point, reconcile updated sources, backfill with `sync --full` if required, and rerun `check --require-current --record --json`. Verify both KPIs and record IDs on the dashboard before resuming schedules. On the fixture, a +100-cent fix must raise net sales from 4,200 to 4,300 cents once, and the next run must yield `new_raw=0`.

**Upgrade and rollback.** Back up first. On databases already carrying migrations 004 and 005, `sql/006_publication_guard.sql` can be applied inside a transaction by the schema owner before syncing; the script only replaces a view and alters no data. For milestone 20, reader privileges are granted separately via [SQL 007](METABASE_HANDOFF.md#bi-role-cutover). `sync` also installs the guard view during schema initialization. Refresh Metabase cards with the matching image version. To roll back, keep writes paused on the suspect database and restore the pre-milestone-17 image and card definitions; keeping the view is harmless, and writers should only resume after independent checkpoint verification.

### Staging Detail Verification

When source files are provided, `check` compares every normalized field against the latest eligible version per ID. `coverage` separates per-table detail checks from reference totals and marts.

| Table | Fields checked beyond keys and version hash |
|---|---|
| `stg.orders` | Customer, channel, status, created/paid/updated timestamps, currency, shipping, tax, and order total |
| `stg.order_items` | Owning order, SKU, product name, quantity, unit price, and discount |
| `stg.refunds` | Order, item, currency, status, amount, refunded timestamp, and updated timestamp, including non-succeeded refunds |

`detail_counts` tallies individual mismatched fields plus missing or extra rows within the comparison scope. Each table emits at most 10 sample entries in `reconciliation_errors`, recording only the ID and field name or error kind. Skipped tables are omitted from `detail_counts`. KPI diffs remain tracked independently.

For instance, on the 3-order fixture, changing `ITM0000001` unit price and discount from 1,000 and 200 to 1,100 and 400 cents leaves line merchandise unchanged at 1,800 cents. Even though all 14 SQL checks pass and net sales equal 4,200 cents, `stg.order_items` reports two field mismatches, checkpoint reports `FAIL`, and snapshot reports `DRIFT`.

### Accepted Publication History

Both `sync` and `check` validate source type, ID, UTC timestamp, hash, and item ownership across **all** eligible versions before choosing the latest version. Only published versions reserve a version slot; rejected or pending payloads may be corrected and resubmitted. See [accepted history rules](ACCEPTED_HISTORY.md).

| `history_status` | Meaning within the supplied source scope |
|---|---|
| `PASS` | All eligible keys checked and backed by valid publication evidence within scope. With delta files or missing sources, overall snapshot status remains `UNKNOWN`. |
| `FAIL` | Version conflict, item ownership conflict, or publication evidence error. Exits with code 1. Inspect `source`, `id`, `updated_at`, and `published_run_id` in `history_issues` (plus `owner_id` and `claimant_id` on ownership conflicts). |
| `UNKNOWN` | Unable to verify completely. Inspect `history_note`, file read errors, or `UNVERIFIED_LEGACY` for pre-migration keys lacking publication proof. An operator role with staging access but without raw access can still verify KPIs. `hub_reader` accesses only aggregate views and cannot run `check`. |
| `SKIP` | SQL-only mode, missing checkpoint, or missing source files. |

`--acceptance` requires `history_status = PASS` while still allowing `PENDING` if all other checks pass. When an older version has a mismatched hash, compare against the published version and request a corrected version with a newer timestamp; never overwrite accepted history.

Once view 006 validates the accepted version and publishing run, two batch queries verify staging lineage. On full snapshots, queries inspect all current rows in the database; on delta files or incomplete sources, checks cover only eligible IDs present in the input. Unpublished pending versions do not require history entries yet. `history_issue_count` counts total issues found while `history_issues` retains up to 10 examples.

| Indicator | Meaning |
|---|---|
| `MISSING_VERSION` or `STAGING_*` | View 006 rejected a current staging version. When checked with source files, history also reports `FAIL`. Do not certify the snapshot at this cutoff. |
| `MISSING_RAW`, `RAW_AFTER_PUBLICATION`, `RAW_PAYLOAD_MISMATCH` | Missing raw row, first raw observation occurred after publication, or hash recomputed from raw payload differs from accepted hash. Legacy IDs are trimmed as in migration 004. First observation may belong to a failed or deferred run. |
| `MISSING_ITEM_OWNER`, `ITEM_OWNER_MISMATCH`, `ITEM_OWNER_RUN_MISMATCH`, `ITEM_RUN_MISMATCH` | Current item lacks ownership, owner run never published the order, or item publishing run differs from order publishing run. Former item owners remain recorded after line replacement. |
| `UNVERIFIED_LEGACY` | Legacy observation lacking publication proof or raw record for runs started prior to migration 004. Remains `UNKNOWN` when no other errors exist. |

If evidence is missing, pause writes, save the JSON report, and reconcile against a verified backup on a separate database. Never reconstruct accepted history solely from raw observations; this check cannot recover versions deleted from both sources and database. Rolling back milestone 18 via an earlier image leaves schemas and privileges intact; resume schedules only after data verification.

### Standalone Check Timing

Measured in isolated Docker with PostgreSQL 17 and Python 3.12 after a full load using `time.perf_counter()` across three consecutive `run_check(..., require_current=True)` calls without recording audits or clearing caches. SQL calls count `psycopg.Cursor.execute` invocations inside the function, including `SET` statements and excluding driver transaction commands. Timings include connecting, reading files, checking, and computing KPIs, and exclude generation, sync, and container startup.

| Source | SQL calls per check | Three trials (s) | Median (s) | Net sales (cents) |
|---|---:|---|---:|---:|
| 3-order fixture, cutoff 2026-10-05 00:00 UTC | 17 | 0.050 · 0.043 · 0.039 | 0.043 | 4,200 |
| 10,000 orders, seed 20261213, cutoff 2026-12-14 00:00 UTC, `acceptance=True` | 17 | 2.348 · 2.175 · 1.906 | 2.175 | 86,270,000 |

All six checks returned `CURRENT` with zero differences per table. Query count stayed constant across sizes, while data scanned and payload hash verification scale with current record count.

### Choosing the Right Check Scope

- `check` defaults to treating `orders.json` and `refunds.csv` as complete snapshots. The 3-order fixture works without a manifest. `--acceptance` additionally requires a complete manifest and 10,000 published orders.
- If the files contain only deltas, pass `check --changes --data-dir <dir>` even when both files are present. Only supplied IDs are checked, skipping the manifest, reference totals, and full-source mart comparisons. File contents alone cannot distinguish full snapshots from partial updates.
- When one source file is missing or a published ID is absent from the snapshot, scope becomes `incomplete`. If the upstream source retains only future revisions of a published ID, supply the checkpoint-era source copy to verify at the checkpoint. `--sql-only` skips all local files.

### Checking the Order Snapshot Before Cutoff Filtering

Both the [mock API](../commerce_hub/mock_api.py) and `check` share the [order key contract](../commerce_hub/orders_contract.py). Each trimmed `order_id` may appear at most once in `orders.json`. The entire file is checked, including rows at or after `upper`, and even when the CSV is missing. Pass `--changes` when an orders file intentionally carries multiple revisions. `refunds.csv` may contain multiple revisions of a refund, and same-version conflicts remain checked across eligible rows.

| Error code | Handling |
|---|---|
| `INVALID_SNAPSHOT` | Verify top-level JSON array, order object structure, non-empty string ID, and timezone-aware `updated_at`. |
| `DUPLICATE_ORDER_ID` | Require exactly one current row per ID in the export, even if duplicate rows are identical or have different timestamps. |
| `VERSION_CONFLICT` | Same ID and UTC timestamp with different raw payload hashes. Reconcile the authoritative version upstream before rerunning; takes precedence if another version of that ID exists. |

For example, appending a duplicate copy of `ORD000001` to the 10,000-order dataset causes `check --acceptance --require-current --json --record` to exit with code 1, `scope=snapshot`, `snapshot_status=DRIFT`, and `coverage["orders.json"]=FAIL`. SQL checks still execute, while whole-mart comparisons requiring a valid orders source report `SKIP`. `source_counts.orders` in JSON and recorded audits contains:

```json
{"rows":10001,"distinct_ids":10000,"error_code":"DUPLICATE_ORDER_ID","order_id":"ORD000001","field":"order_id"}
```

After verifying and removing the extra copy, rerunning the command on the published seed yields `CURRENT` and 86,270,000 cents. Restart the mock API if its mounted `orders.json` changed.

### Mart Keys and Product Labels

`no_duplicate_keys` checks uniqueness across orders, daily sales, cohorts, and product sales. The latter two use Vietnam paid date, channel, and currency, with product sales adding `sku`. Duplicate rows are rejected even when all measures are zero.

The demo catalog assigns one name per SKU. With a full snapshot, `coverage["stg.order_items"]` checks SKU and product name per `(order_id, item_id)` and `coverage["mart.product_sales"]` checks report labels. `--sql-only` detects inconsistent labels inside the database. If both staging and marts carry the same wrong name, source files are needed to detect the drift.

### Interpreting Per-Source Counts

In `source_counts.orders` and `source_counts.refunds`, `rows` counts raw rows read and `distinct_ids` counts distinct valid IDs prior to cutoff filtering. If the orders JSON array cannot be read, both snapshot diagnostics are `null`. During version comparison, `eligible` counts rows with `updated_at < upper` and `pending` counts remaining rows. Staging comparison uses each ID's latest eligible revision. The counters below count IDs; unchecked sources report `null`.

| Indicator | Action |
|---|---|
| `missing` | Eligible ID absent from staging. For orders older than `upper - 48h`, confirm the API returns them and run `sync --full`. Orders inside the 48-hour boundary and CSV refunds resolve with `sync`. |
| `hash_mismatch` | Inspect the source data. If the source revision is newer, follow the command in `action`. If timestamps match or the source appears older than staging, request a source fix with a newer `updated_at`. |
| `missing_from_source` | Verify snapshot completeness. Missing CSV rows do not delete refunds from staging. |
| `unverifiable` | Only a pending revision was seen for an already-published ID. Supply the checkpoint-era snapshot to verify. |

Only backfill after verifying the upstream source. The mock API loads `orders.json` at startup, so restart it after fixing demo source files. With real APIs, confirm historical range retrieval is still supported.

```bash
docker compose run --rm -T pipeline python -m commerce_hub sync --full --json
docker compose run --rm -T pipeline python -m commerce_hub check --json
```

`--full` widens the order extraction window back to epoch while still enforcing [accepted history rules](ACCEPTED_HISTORY.md). Verify zero mismatched IDs, exact cent totals, and that a rerun on the same sources reports `new_raw_versions=0`, `orders_published=0`, and `refunds_published=0`.

### Recording and Querying Check Results

[Migration 005](../sql/005_reconciliation.sql) applies automatically during `sync` schema initialization; back up before upgrading. Uncollected historical counters store `NULL`. During sync, the full CSV is scanned so `refunds_pending` is known, whereas the API returns only rows inside the extraction window so pending orders require a snapshot check.

Run `check --record --json` as the pipeline role to persist a summary for both passing and failing checks. This adds a separate write transaction after read-only checks. Each row binds to the exact `run_id` and `window_upper` checked, even if a later run shares that cutoff. `coverage` stores history status and `require_current` when set; older audit rows may omit both keys. On snapshot key violations, `source_counts.orders` records the error code, field, and offending `order_id` when known; older audit rows may lack these fields. `differences` and `history_issues` appear only in the CLI/JSON report. On `RECORD_ERROR`, the command exits 1 without confirming a `check_id`; inspect the checked run and timestamp before retrying. With `hub_reader`, run `SELECT * FROM mart.bi_operations ORDER BY run_id DESC`. Pipeline owners can inspect details via:

```sql
SELECT r.run_id, r.window_upper, r.orders_published, r.refunds_published,
       r.refunds_pending, c.checked_at, c.scope, c.passed,
       c.checkpoint_status, c.snapshot_status, c.coverage->>'history' AS history_status,
       c.coverage->>'require_current' AS require_current, c.source_counts
FROM ops.pipeline_runs r
LEFT JOIN ops.reconciliation_runs c ON c.run_id = r.run_id
WHERE r.status = 'success'
ORDER BY r.run_id DESC, c.checked_at DESC, c.check_id DESC
LIMIT 20;
```

### Verification Results

With seed 20261213, cutoff `2026-12-14T00:00:00Z`, and 10,000 orders, run 1 published `REF000001` at 7,600 cents and run 2 updated the same amount. Re-inserting an older copy modified to 7,601 cents and regenerating the manifest kept net sales at 86,270,000 cents, while `check` caught the conflict against run 1, reported checkpoint KPIs as `PASS`, history as `FAIL`, and snapshot as `DRIFT`. On the 3-order fixture (600 -> 700 cents plus an older row edited to 800 cents), net sales remained 4,100 cents and the conflict was caught.

On clean sources at run 2, `run_check(acceptance=True)` was timed in Docker against PostgreSQL 17 with `time.perf_counter()`, discarding one warm-up call. `SELECT` count reflects cursor queries excluding transaction-control statements and container startup.

| Version | SELECTs | Three trials (s) | Median (s) |
|---|---:|---|---:|
| Milestone 10 (`38cb755`) | 8 | 1.002 · 0.940 · 1.002 | 1.002 |
| Milestone 12 | 11 | 1.243 · 1.402 · 1.819 | 1.402 |

Three additional batch queries verify accepted versions, item ownership, and legacy unverified entries. The 0.400 s median difference reflects only these three local trials.

On PostgreSQL 17 with seed 20261213 and 5 refunds appended via seed 9999, all three checks passed at the active checkpoint:

| Cutoff | New raw | Published refunds | Pending refunds | Net sales (cents) |
|---|---:|---:|---:|---:|
| Exact timestamp of the 5 refund updates | 5 | 0 | 5 | 86,270,000 |
| 1 second later | 0 | 5 | 0 | 86,250,150 |
| 2 seconds later | 0 | 0 | 0 | 86,250,150 |

The [integration test suite](../tests/test_integration_db.py) also simulates `ORD000003` outside the 48-hour lookback window: `sync --full` restores net sales from 2,200 to 4,200 cents and a rerun introduces zero duplicates.
