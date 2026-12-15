# Metabase Dashboard Verification and Handoff

## Reproducing from a Clean Checkout

Use Docker Compose with `!reset` and `!override` support, PowerShell 7, and synchronized host clocks. Run the command below from the repository root:

```powershell
pwsh -NoProfile -File ./scripts/demo.ps1
```

The [script](../scripts/demo.ps1) generates a random Compose project name, a fresh PostgreSQL 17 volume, an empty Metabase application database, and Metabase v0.65.9.4 pinned by digest in [Compose](../docker-compose.yml). It creates a disposable admin account to drive the API. All cards query data through `hub_reader`. The Metabase service binds only to loopback. Temporary directories and volumes are removed on completion.

The [API test suite](../tests/metabase_demo.py) runs on demand so the two PR jobs continue to require only Python and PostgreSQL. Run the demo whenever you modify dashboard SQL, parameter bindings, card layout, provisioning logic, or the Metabase image version. Pass `-Interactive` when you need to inspect the UI manually after the automated checks pass.

### Expected Results

1. On the 3-order fixture, run [provision](../dashboard/provision.py) twice. The managed collection contains one dashboard, three tabs, and 14 cards. Dashboard, tab, and question IDs as well as card positions stay unchanged. Queries execute through the saved dashboard cards and Metabase parameter mappings.
2. Channel filters `all`, `web`, and `marketplace` return net sales of USD 42, 22, and 20 and cohort orders of 3, 2, and 1 respectively. Event date 2026-10-02 records −USD 6. Paid cohort 2026-09-30 shows a post-refund AOV of USD 12. 2026-09-01 shows an empty AOV state.
3. On a separate 10,000-order demo database, still via `hub_reader`, after rejecting the invalid batch, run provision twice against the existing collection. Verify all three reports and all operational card values.
4. Restore the valid CSV, confirm run 5, and then stop and restart PostgreSQL, the mock API, Metabase, and the Metabase application database. Re-verify IDs and query all 14 saved cards with caching bypassed. Do not rerun provision after restarting.

To test recovery even when volumes are lost, run the [recovery drill](RECOVERY.md) with `-Recovery`. That step verifies saved IDs and API queries on the restored instance before any reprovisioning.

## BI Role Cutover

In milestone 20, [SQL 007](../sql/007_dashboard_access.sql) grants `hub_reader` usage on schema `mart` and `SELECT` on exactly five schema-owner views. The table below lists the source columns used by the [six queries](../dashboard) and [14 cards](../dashboard/provision.py).

| SQL and cards | Mart view | Columns read |
|---|---|---|
| 01 · 4 overview cards, 02 · 2 charts | `bi_daily_sales` | `event_date_vn`, `channel`, `paid_orders`, `merchandise_sales_cents`, `refunds_cents`, `event_net_sales_cents` |
| 03 · 4 cohort cards | `bi_daily_order_cohorts` | `paid_date_vn`, `channel`, `paid_orders`, `refunded_orders`, `merchandise_sales_cents`, `known_refunds_cents`, `cohort_net_sales_cents` |
| 04 · 1 product table | `bi_product_sales` | Paid date, channel, `sku`, `product_name`, `units_sold`, and the three amount columns from SQL 03 |
| 05 · 2 operations cards | `bi_operations` | Latest 50 runs, run ID and publication cutoff, timings, status, counts, SQL check result, and matching reconciliation run. Exposes only allowlisted error codes or `OTHER`. |
| 06 · 1 reconciliation table | `bi_reconciliation` | Whole-source order, merchandise, refund, and cent differences across the three reporting layers |

`hub_checker` is a `NOLOGIN` role for operators authorized to inspect detail rows, including customer IDs and raw payloads for hash verification. It holds read privileges needed by `check --require-current`, with no write access to audits/staging and no access to quarantined payloads. Do not grant this role to Metabase. The pipeline account runs `sync` and `check --record`.

1. Keep existing connections and dashboards running while testing on an [isolated recovery copy](RECOVERY.md). Back up both databases and record image versions, card definitions, role memberships, and current grants. In `psql`, save `\du+`, `\dn+`, `\dp stg.*`, `\dp mart.*`, `\dp ops.*`, `\dp raw.*`, and `\ddp` outputs in restricted storage.
2. Fresh clusters create the role via `docker/init-db.sql`. On existing volumes, verify role names first, run `CREATE ROLE hub_checker NOLOGIN` if missing, and grant it to approved reconciliation accounts. Confirm `hub_reader` owns no objects, is not a superuser, and has no broad group memberships.
3. From a milestone-19 database that already has the five views, apply `sql/007_dashboard_access.sql` as the schema owner inside a transaction. Test first with `BEGIN`, `\i sql/007_dashboard_access.sql`, and `ROLLBACK`, then re-apply and `COMMIT` on the copy. On older databases, let `sync` run schema initialization after taking a backup. SQL 007 revokes old privileges and default privileges granted by the executor. Audit separately for any grants via `PUBLIC`, other groups, or other object owners.
4. Rebuild images. For legacy card upgrades only, rerun `dashboard/provision.py` on the test copy and test every filter and operational card. When restoring a milestone-20 database, verify the saved dashboard **before** running provision. Use the [direct reader login test](../tests/reader_access.py) to check the five views, six SQL queries, denied queries, and denied writes.
5. Once verified, pause syncs, apply the privilege cutover, and refresh cards in the same maintenance window. If a card hits a permission error, check the target database, role, SQL 007, and the SQL stored on the card—avoid granting schema-wide read privileges. If `check` reports missing privileges, verify `hub_checker` membership on the dedicated reconciliation account.

**Operational columns used in cards**

- Run status uses `run_id`, `status`, `mode`, `window_lower`, `window_upper`, `duration_seconds`, `orders_fetched`, `refunds_fetched`, `orders_published`, `refunds_published`, `new_raw_versions`, `quarantine_count`, `check_result`, and `error_code`.
- Publication status uses `published_run_id`, `published_at`, `published_lower`, `published_upper`, `publication_error`, `age_seconds`, `published_checks`, and `pending_at_sync`. Reconciliation uses `check_id`, `checked_at`, `scope`, `audit_passed`, `checkpoint_status`, `snapshot_status`, `history_status`, `pending_orders`, and `pending_refunds`.
- The difference table uses `diff_paid_orders` and nine `diff_…_cents` columns covering merchandise, refunds, and net sales across `daily`, `cohort`, and `product`. See the [full view definitions](../sql/007_dashboard_access.sql) for additional columns available to standalone SQL.

## Reading the Data Operations Tab

When upgrading, back up the Metabase application database and duplicate any customized dashboards before provisioning. Rebuild the image and run `sync` before running `python dashboard/provision.py`. Schema initialization creates or refreshes `ops.quality_checks_v1` from the [Python check registry](../commerce_hub/quality.py). Historical runs retain their stored check results; the dashboard validates stored evidence against the v1 name set without re-running SQL against historical data.

- **Latest attempt** displays the most recent run. Fetched and Published show source rows read and records actually published, formatted as `orders / refunds`.
- **Publication** displays the run ID and cutoff only when the [publication point is valid](RECONCILIATION.md#verifying-the-publication-point-before-backfilling). If it shows `Invalid · CUTOFF_MISMATCH` or another error code, pause writes and inspect `ops.publication_guard`. The left-hand Latest attempt column may still show `14/14 passed`. The Publication column never falls back to stale check timestamps or stale audit results. Before any successful run, the card shows `Not published`.
- Window start and Cutoff are the inclusive lower bound and exclusive upper bound of the order-extraction window. Full loads start at the Unix epoch. Displayed timestamps use `Asia/Ho_Chi_Minh`. Age measures elapsed time from completion until query execution. Refunds waiting at sync counts pending refunds observed at publication time.
- **Reconciliation** reads the latest `check --record` entry matching both `published_run_id` and `published_upper`. `Not recorded` means no audit row exists for that run yet. History shows accepted-history verification status. Waiting orders / refunds reflect file rows pending at check time, which may differ from pending counts at sync time. `?` denotes an unknown value. See [reconciliation rules](RECONCILIATION.md).
- **Staging minus marts** shows monetary differences in cents. Paid orders applies only to the Paid cohort row. **Sync history** displays fetched / published counts for each source alongside the window, new raw versions, and error code. For example, `908 / 5` means 908 refund rows read and 5 revisions published.

| SQL checks | Interpretation of run evidence |
|---|---|
| `14/14 passed` | Exact 14 v1 check names present once each, non-empty descriptions, and zero failures. |
| `Failed` | At least one recorded check failed. |
| `Incomplete` | Missing, extra, duplicate, or unknown check names, or a passing check missing a description or reporting non-zero `failed_count`. |
| `No evidence` | A successful run with no recorded check rows. |
| `Not run` | An unsuccessful run that stopped before SQL checks, e.g., during normalization. |

## Invalid-Batch and Recovery Drill

Recorded in an isolated environment on December 14, 2026 using seeds 20261213 and 9999. The run IDs below apply to a fresh database sequence.

| Run | Scenario | New raw | Published refunds | Active published run | Net sales (cents) |
|---|---|---:|---:|---:|---:|
| 1 | Full load | 10,903 | 903 | 1 | 86,270,000 |
| 2 | Same input | 0 | 0 | 2 | 86,270,000 |
| 3 | Five late refunds | 5 | 5 | 3 | 86,250,150 |
| 4 | Reject REF900001 | 1 | 0 | 3 | 86,250,150 |
| 5 | Valid CSV restored | 0 | 0 | 5 | 86,250,150 |

When investigating an error, replace `4` with the failing `run_id`. BI users see only the allowlisted error code in `mart.bi_operations`. The detailed diagnostic query below is for the pipeline owner in a read-only session; never expose raw error messages on dashboard cards or shared logs.

```sql
SELECT r.run_id, r.status, r.new_raw_versions, r.orders_published, r.refunds_published,
       q.error_code, q.source_id, q.error_message,
       c.run_id AS published_run, c.last_successful_upper
FROM ops.pipeline_runs r
LEFT JOIN ops.quarantine q ON q.run_id = r.run_id
LEFT JOIN ops.checkpoints c ON c.source_name = 'commerce_hub'
WHERE r.run_id = 4;
```

With the demo seed, `REF900001` references `ORD000001`, which is pending payment. The pipeline halts at `VALIDATION_ERROR` before running SQL checks. Raw rows increase from 10,908 to 10,909 and quarantine count increases from 0 to 1. Staging remains at 10,000 orders, 16,841 items, and 908 refunds. The checkpoint preserves its `run_id` and cutoff, and all three marts show zero cent drift.

Verify the upstream fix with the data provider. In the demo, remove the invalid CSV override and run `sync` plus `check --acceptance --record`. Outside the demo, run `check --record` with a complete snapshot. Confirm the new published run ID, SQL check results, totals, and pending counts. Run 4 remains preserved in run history. See [failure screenshot](demo/data-operations.png) and [recovery screenshot](demo/recovered.png).

## Rolling Back to a Previous Version

If cards break, keep writes paused. Roll back uncommitted transactions or revert to the previously verified combination of databases, roles, grants, card definitions, and container image. Reconcile checkpoints, IDs, history, and totals before resuming syncs. Code prior to SQL 007 granted broader read privileges, so restrict user access while investigating. Keep the newer database copy available to reconcile any activity after the backup timestamp.
