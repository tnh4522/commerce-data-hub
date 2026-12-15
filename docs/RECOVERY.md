# PostgreSQL and Metabase Recovery Rehearsal

Run from a clean checkout using PowerShell 7 and Docker Compose with `!reset` and `!override` support. Sufficient disk space is required for two sets of volumes and two dump files. This exercise runs on demand outside the two CI jobs.

```powershell
git rev-parse HEAD
git status --porcelain
pwsh -NoProfile -File ./scripts/demo.ps1 -Recovery
```

Record the commit SHA, reconciliation summary, and printed timings. The script exits non-zero if any step fails. The [demo](../scripts/demo.ps1) generates a random project name, config from `.env.example`, a disposable Metabase account, and synthetic data. The [recovery script](../scripts/recovery.ps1) accepts only temporary projects created by the demo. Never use these scripts to back up a production system; temporary backups and passwords are deleted on exit.

## Checkpoint and Backup Capture

1. Run the [API verification sequence](METABASE_HANDOFF.md) against the 3-order fixture and the 10,000-order dataset. Verify run 2 reports `new_raw=0`, run 3 publishes five late refunds, run 4 rejects the invalid CSV, and run 5 recovers. Restart with the same volumes, verify the dashboard, and record the final check.
2. Wait for all writers to finish. Stop Metabase and the mock API while keeping both PostgreSQL instances on the internal network. Capture all checkpoint rows, raw row counts, quarantine counts, audit counts, event-day cent totals, and SHA-256 digests for each history table. When hashing, sort `raw.accepted_versions` and `raw.item_owners` by primary key and join JSON rows with LF.
3. Run `pg_dump -Fc` separately for `commerce` and `metabaseappdb`. Copy the binary files via Compose. Keep the matching `orders.json`, `refunds.csv`, `manifest.json`, and `dashboard-ids.json`. The 3-order fixture database is only for initial filter checks and is excluded from the 10,000-order dashboard restore scope.
4. Hold all six SHA-256 checksums in memory. Deliberately truncate a secondary copy of `commerce.dump`; the verifier must reject the corrupted copy before touching the restore target. Re-verify every file in the intact backup set before launching target services.

## Target Verification Before Opening Writes

- The `restore`-suffixed project uses fresh networks and volumes with no ports published to the host. Mount copies of the source files read-only. Start both PostgreSQL 17 services first. PostgreSQL initializes the two database owners (`hub_admin`, `metabase`) and `hub_reader` with passwords matching the saved Metabase connection configuration. From milestone 20 onward, `hub_checker NOLOGIN` must also be created before restoring grants, as per-database dumps exclude cluster-wide roles.
- Run `pg_restore --exit-on-error --single-transaction` into each empty database while preserving owners and read grants. Compare all SQL results against the captured checkpoint baseline. Run `check --acceptance --require-current --json` against the restored source files and verify exit code, published run ID, and totals. Never run `sync` or `check --record` during pre-cutover verification.
- Start Metabase against the restored application database. Open a fresh API session to read the dashboard by its original ID, compare tab IDs, card IDs, and card positions, and query all 14 cards with `ignore_cache=true` via `hub_reader`. Verify all three reports, 14 SQL check states, snapshot status, and error history. Do not recreate accounts, connections, collections, or dashboards. Re-check SQL totals after querying.

## Abort and Rollback

If any verification fails, keep user connections on the original system, isolate the restore target, and inspect checksums, versions, grants, checkpoints, and error messages. Retry onto a fresh volume using the intact backup set; never run `provision` to mask missing IDs. In the demo, the script tears down the restore project even on failure, re-verifies the original source files and business database, and then cleans up the demo project without altering any external connections.

If the script is forcefully interrupted, inspect the printed project name and temporary path via `docker compose ls -a`. Inside that run's temporary directory only, inspect each project with `ps -a`. Clean up the restore target first, then follow the [demo cleanup instructions](../README.md#isolated-demo-on-powershell-7) for the primary demo project. The command below applies only once `restore.yml` exists; substitute the verified target project name and replace `ps -a` with `--profile tools down --volumes` only for the matching project.

```powershell
docker compose -p 'hubdemo…restore' -f docker-compose.yml -f scripts/benchmark.compose.yml -f demo.yml -f restore.yml ps -a
```

For operational backups, store checksums, role restoration scripts, encryption keys, and connection secrets separately in restricted storage. Restrict access to dump files because the Metabase application database holds connection details. Never commit dumps, environment files, tokens, source records, or full logs to GitHub.

## Milestone 20 Run (December 15, 2026)

Executed `scripts/demo.ps1 -Recovery` on a clean export of [9d8a561](https://github.com/tnh4522/commerce-data-hub/commit/9d8a5618a7dfa39098aef2953421ab1b989731d2) with PostgreSQL 17 and Metabase v0.65.9.4. The same revision produced the [sync and check benchmarks](BENCHMARK.md). Timestamps below are UTC.

| Evidence | Result |
|---|---|
| Runs 1 and 2 | 86,270,000 cents; run 2 read 903 refunds, `new_raw=0` |
| Runs 3 and 4 | 86,250,150 cents; run 4 rejected with `VALIDATION_ERROR`, keeping run 3 at `2026-12-15T09:00:14Z` |
| Run 5 after restore | `2026-12-15T09:00:36Z`, 10,909 raw rows, 1 quarantine row, 6 recorded checks |
| 10,908 accepted versions | `1efd39e0fa57bbae18ef6aa29be4ec288c957c5903d183e335ee350ddacbffa5` |
| 16,841 item owners | `7c0d0b6a2a5f89516adfce135d3f428d3224d61734e1d90bb3e8614e27809998` |
| Dashboard 1 | 3 tabs, 14 cards, and card positions kept identical IDs. All three reports showed 0 cent diff. History kept run 4; run 5 passed 14/14 checks. |

Backup took **2.072 seconds** and recovery took **76.068 seconds** in a single local run with images pre-pulled. The corrupted copy was rejected before writing. Dashboard cards were verified both after restart and on the restored database prior to any reprovisioning. The [direct reader login test](../tests/reader_access.py) confirmed `hub_reader` reads only the five views, executes all six queries, cannot read customer IDs, raw rows, quarantine details, or raw error messages, and cannot write data. Original database state and source files still matched the checkpoint after tearing down the restore target.

## Milestone 15 Run (December 15, 2026)

Executed from a clean checkout of [4de155a](https://github.com/tnh4522/commerce-data-hub/commit/4de155aa799ba56bb0e06e191a0e22238ae762b9). The same commit passed 35 unit tests, 39 integration tests including the reset guard, and [9 benchmark runs](BENCHMARK.md). The Metabase rehearsal ran separately with `-Recovery`. Run 4 kept the run-3 checkpoint at `2026-12-14T17:23:22Z`. Timestamps below are UTC.

| Verification | Pre-backup and post-restore |
|---|---|
| Publication and exclusive cutoff | Run 5, `2026-12-14T17:23:47Z` |
| Source and staging | 10,000 orders, 16,841 order items, 908 refunds |
| Raw, quarantine, recorded checks | 10,909, 1, 6 |
| 10,908 accepted versions | `24a93c03dfe88b1852fdfd5ec391c85ca30b3ca9f9c0f7fed5aa00763df57a18` |
| 16,841 item owners | `7c0d0b6a2a5f89516adfce135d3f428d3224d61734e1d90bb3e8614e27809998` |
| Status | `PASS` at checkpoint, `CURRENT` snapshot, 14/14 checks passed |
| Dashboard 1 | Same IDs across 3 tabs and 14 cards, 86,250,150 cents, zero diff across all three reports |

The corrupted copy was rejected. After the drill, checkpoints, history hashes, cent totals, row counts, and original source files still matched. Hashes match within each drill run because late-refund timestamps vary when datasets are regenerated.

Backup took **1.913 seconds** measured from starting dump creation after writers stopped. Recovery took **72.758 seconds** from backup verification through final API queries and SQL reconciliation, covering volume creation, PostgreSQL startup, restoring both databases, source checking, and Metabase startup with cached local images. Image pulls, off-site backup retrieval, and client cutover are outside this timer.

Zero records were lost relative to the checkpoint during this paused-writer test. In live operation, changes occurring after the latest consistent backup can be lost unless WAL archiving or replay is available. System owners should set Recovery Time Objective (RTO) and Recovery Point Objective (RPO) targets before finalizing backup schedules and recovery procedures.
