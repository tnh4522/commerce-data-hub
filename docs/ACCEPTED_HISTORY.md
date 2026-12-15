# Publication History and Database Upgrades

The first `sync` after updating applies [migration 004](../sql/004_accepted_history.sql) on both fresh databases and existing volumes. Stop all writers and test restoring a backup before upgrading a live volume. The pipeline holds the writer lock while applying the migration inside the schema-initialization transaction and records version 4 in `raw.schema_migrations`. That transaction completes before reading sources, so a subsequent extraction failure still keeps the updated schema.

## When a Version Reappears

- The [pipeline](../commerce_hub/pipeline.py) inserts received payloads into `raw.records` before business validation. `first_seen_run_id` always points to the first run that observed the payload, even if that run failed or a refund was still pending cutoff eligibility.
- The [history validator](../commerce_hub/history.py) checks every order inside the API window and every refund with `updated_at < upper` against `raw.accepted_versions` before picking the latest version. The same source type, normalized ID, and UTC timestamp with a different hash triggers `VERSION_CONFLICT`, even when staging already holds a newer version. Re-sending the exact older version leaves current staging untouched.
- `raw.item_owners` records the first known `order_id` for each `item_id`. Removing a line item from an order preserves that ownership. Moving an item ID to a different order raises `VALIDATION_ERROR`. On conflict, inspect `ops.quarantine` by `run_id`, fix the source, and rerun.
- Only versions actually written to staging are recorded in accepted history. History, staging, passing quality-check results, and the checkpoint commit together. If publication fails, a corrected version that was never published may reuse an older timestamp. Correcting an already-published version requires a newer `updated_at` from the source.

### Replacing an Order Line with an Existing Refund

A `refund_id` belongs to a single order. You can update the `item_id` of an already-published refund when the same batch supplies newer versions (`updated_at` greater than staging) of both the order and the refund. Both must fall within the sync window, and the target item must belong to that order's new snapshot. Changing only the refund amount or status follows the standard versioning rules.

For example, starting from the [3-order fixture](../fixtures/three_orders_orders.json), replace `ITM0000001` on `ORD000001` with `REPLACEMENT`. In the [refunds CSV](../fixtures/three_orders_refunds.csv), keep `REF000001`, the order ID, and 600 cents, and point `item_id` to `REPLACEMENT`. Set `updated_at` on both the order and the refund to `2026-10-05T00:00:00Z` after loading the originals at that cutoff. Restart the mock API and sync with a cutoff after that timestamp. If the order falls outside the 48-hour lookback window, run `sync --full`.

The pipeline validates the final state of the entire batch before writing. Every already-known refund still requires a valid order line even if omitted from the CSV or if a line-move update is pending. Only succeeded refunds count toward the target line's refundable merchandise limit. During publication, the pipeline inserts the target line, updates refund references, and then deletes removed lines for updated orders. Ownership of the old item ID remains in `raw.item_owners`.

If the batch is rejected, inspect `source_id`, `error_code`, and `error_message` in `ops.quarantine` and reconcile all related refunds before retrying. If you need to roll back to an older image, preserve history and pre-change source files and hold batches containing item-reference moves because older code may delete the old line before updating refunds.

### When a Line-Move Refund Has Not Passed the Cutoff

The CSV may contain a newer refund revision with `updated_at >= upper`. Before writing staging, the [pipeline](../commerce_hub/pipeline.py) compares the latest pending revision for each refund ID against the revision eligible at the cutoff. If a pending revision moves an existing refund to another line present in an order version about to be published, the entire batch halts with `PENDING_REFUND_MOVE`. This holds back the order revision until the next run. The rule depends solely on `updated_at` and is independent of the refund's `status` column.

| Scenario | Outcome |
|---|---|
| Old item kept or replaced, new item in the order, refund move at or after cutoff | Checkpoint, staging, item ownership, and accepted history stay unchanged. Raw stores the observed payloads. |
| Refund move before cutoff, order also newer and within window | Both publish in the same transaction after checking order ownership, target item, and refund cap. Any SQL error rolls back both. |
| Multiple refunds on an order or multiple orders in a batch | A single pending line move holds the whole batch. The error reports the refund count and the latest timestamp the cutoff must pass. |
| Brand-new refund not yet seen at cutoff, or pending edit changing only amount or status on the same item | Does not hold the order. Only eligible revisions affect totals. |
| Newer pending revision cancels the line move | Evaluated using the latest revision by timestamp regardless of CSV row order. Conflicting timestamps for a move trigger `VERSION_CONFLICT`. Once eligible, all versions still undergo conflict checks. |
| Source fixes an unpublished revision or drops the refund from the next CSV | Re-evaluated against the new CSV. Nothing is replayed from raw or inferred as deleted. Already-published refunds still require a valid item even when omitted from the CSV. |
| Target item missing from the candidate order revision | Requires another order revision containing the target item. If the current line is missing, referential checks still reject the batch. |
| Move to a different order, over-refund, or missing order update once the move becomes eligible | Batch rejected. Source must be corrected per the data contract. |

**Case C5 on the 3-order fixture.** Times below are October 2026 UTC. After a cutoff at `00:00` on October 5, split `ORD000001` into the original line at 1,000 cents and a `NEW` line at 800 cents at `01:00` on October 5. Move `REF000001` (600 cents) to `NEW` at `00:00` on October 6. Before milestone 19, a cutoff at `00:00` on October 6 published only the order, and subsequent full syncs on October 7 and 8 failed with a missing target item. With the fix, run 2 halts, preserves run 1, and records two new raw observations. Syncing on October 7 with the same sources publishes one order and one refund, keeps 4,200 net cents and one reference to `NEW`, and a rerun yields `new_raw=0`.

**Operator procedure**

1. Query `ops.quarantine` by `run_id`. For `PENDING_REFUND_MOVE`, inspect the refund ID, order ID, old item, new item, and required `upper >` timestamp in `error_message`. The run status is `failed` with zero published rows. Once CSV normalization succeeds, `refunds_pending` counts all rows at or after cutoff, including non-move rows.
2. Keep both paired revisions in the sources. Wait until the sync cutoff passes the timestamp in the error and run `sync`. If the order's `updated_at` is earlier than the last successful checkpoint minus 48 hours, run `sync --full`. Then run `check --require-current --json` on the full snapshot and verify the run ID, references, and totals.
3. If the line-move CSV appeared only after the order was already published, `sync --full` will not treat the existing order as new. Ask the source to emit a new revision of the order containing the target item with a newer `updated_at` alongside the unpublished refund move in the same batch. Do not edit timestamps directly in the database.

**Blast radius and rollback.** In the [two-order integration test](../tests/test_integration_db.py), an unrelated order's channel update must also wait. Once valid, the subsequent sync publishes both orders and the refund without adding raw records. A single shared checkpoint remains until per-order deferral tracking is introduced. To roll back to an older image, hold line-move batches first, keep the source files and accepted history, and ask the source to re-emit the paired revisions as described above. Milestone 19 makes no schema or privilege changes.

### Observations with Invalid Source Timestamps

If the API returns an order with a valid ID but an invalid `updated_at`, the pipeline saves the offending row and stops with `EXTRACT_ERROR`. For CSV inputs, invalid source timestamps are caught during normalization. Since schema version 4, payloads with invalid timestamps are stored with `source_updated_at IS NULL`, deduplicated by source type, ID, and hash, with each attempt linked to its observation time in the database. Query as the schema owner:

```sql
SELECT r.source_type, r.source_id, r.id, r.first_seen_run_id,
       i.run_id, i.observed_at, p.status, q.error_code
FROM raw.invalid_observations i
JOIN raw.records r ON r.id = i.record_id
JOIN ops.pipeline_runs p ON p.run_id = i.run_id
LEFT JOIN ops.quarantine q ON q.run_id = i.run_id
ORDER BY r.id, i.run_id;
```

## Upgrade and Recovery Rehearsal

1. Stop syncs, retain the source snapshot matching the checkpoint, and take a `pg_dump -Fc` backup. Create an empty test database with `createdb` and run `pg_restore --exit-on-error -d <test_db> <dump_file>` with matching roles. Confirm the target with `SELECT current_database();`. Perform all rehearsal steps below only on the copy.
2. From the repository root, open `psql -X -v ON_ERROR_STOP=1 -d <test_db>` as the table owner. Record the control metrics below before upgrading, after each migration pass, and after restore:

```sql
SELECT (SELECT count(*) FROM raw.records) AS raw_rows,
       (SELECT count(*) FROM stg.orders) AS orders,
       (SELECT count(*) FROM stg.order_items) AS items,
       (SELECT count(*) FROM stg.refunds) AS refunds,
       (SELECT sum(event_net_sales_cents) FROM mart.daily_sales) AS net_cents,
       c.source_name, c.run_id, c.last_successful_upper
FROM (SELECT 1) seed LEFT JOIN ops.checkpoints c ON true;
```

3. Run the block below in `psql` on a pre-milestone-8 copy. After `ROLLBACK`, `SELECT to_regclass('raw.accepted_versions');` must return `NULL`. Then run the block twice with `COMMIT` instead of `ROLLBACK`. Both passes must yield identical row counts, a single version-4 row, and unchanged control metrics from step 2.

```sql
BEGIN;
SELECT pg_advisory_xact_lock(724001);
\i sql/004_accepted_history.sql
SELECT (SELECT count(*) FROM raw.schema_migrations WHERE version = 4) AS applied,
       (SELECT count(*) FROM raw.accepted_versions) AS versions,
       (SELECT count(*) FROM raw.item_owners) AS owners,
       (SELECT count(*) FROM raw.unverified_legacy) AS unverified;
ROLLBACK;
```

4. Run `check --sql-only` against the upgraded copy. To roll back after commit, keep writers stopped, restore the pre-upgrade dump into a separate database, and reconcile before switching connections back to the older code. If new syncs already ran, preserve both the newer database and sources to reconcile and replay changes after the backup point. Never run the old pipeline against the new schema, as it will ignore accepted history.

### Scope of Legacy Data

Migration 004 backfills `published_run_id` and hashes from current staging. For surviving order lines, the current publishing run is the earliest proof available to the migration. Lines removed before upgrading may lack ownership records. The query below lists raw records that could not be verified at migration time:

```sql
SELECT r.id, r.source_type, r.source_id, r.source_updated_at,
       r.payload_hash, r.first_seen_run_id
FROM raw.unverified_legacy u JOIN raw.records r ON r.id = u.record_id
ORDER BY r.source_type, r.source_id, r.id;
```

This list is frozen at upgrade time. Fallback timestamps previously recorded by older code for malformed payloads are preserved. Backfilling historical versions and removed item owners requires verified snapshots of the relevant past publications. Relying only on whether `first_seen_run_id` succeeded could misclassify a pending refund.

## PostgreSQL 17 Verification Results

On a demo copy from `1d0b16b`, after rollback testing, two migration passes, and restoring the dump into a separate database, all three verification paths preserved 10,908 raw records, 10,000 orders, 16,841 items, 908 refunds, 86,250,150 cents, and the run-3 checkpoint and cutoff. Both migration passes recorded 10,908 accepted versions, 16,841 item owners, and 0 unverified legacy rows. All 14 SQL checks passed on the upgraded copy. The [integration suite](../tests/test_integration_db.py) also exercises an unverified legacy record and a version published after an initial failed run.

### Sync Timing on December 14, 2026

Ran the [benchmark script](BENCHMARK.md#reproduce-the-experiment) with seed 20261213 against the same warm PostgreSQL 17 and mock API containers, using a fresh database per trial. Compares [9 main runs](benchmarks/m8-before.csv) on `1d0b16b` with [9 milestone 8 runs](benchmarks/m8-after.csv) on `e590d84`. Each cell reports median and min–max range in seconds across three trials.

| Step | Pipeline before | Pipeline after | Compose before | Compose after |
|---|---:|---:|---:|---:|
| Full load | 12.360 (11.039–12.393) | 12.267 (12.133–12.710) | 14.704 (13.381–14.726) | 14.854 (14.515–14.939) |
| Rerun | 0.821 (0.787–0.842) | 0.832 (0.782–1.372) | 3.177 (2.952–3.322) | 3.405 (3.140–5.146) |
| Five late refunds | 0.937 (0.832–1.205) | 0.858 (0.798–0.889) | 3.392 (3.340–3.636) | 3.021 (2.946–3.282) |

All 18 syncs passed `check --acceptance`. Reruns produced 0 new raw records and kept net sales at 86,270,000 cents. Five late refunds reduced net sales to 86,250,150 cents.

History lookup issues at most three batch queries for orders, refunds, and item owners. History persistence issues at most three `INSERT ... SELECT` statements. Median in-pipeline rerun time increased by 11 ms, with one trial reaching 1.372 seconds. Three samples per step are insufficient to establish a performance trend. Both incremental steps reread the full CSV because no orders fell inside the 48-hour lookback window.
