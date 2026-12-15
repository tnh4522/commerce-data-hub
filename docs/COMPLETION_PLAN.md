# Commerce Data Hub Completion Plan

**Goal for the next handoff:** enable another engineer to bootstrap the project from a clean checkout, verify monetary totals and order counts in PostgreSQL, and explain a late-arriving refund in Metabase. This plan builds on the Data Integration / SQL / BI portfolio goals in the [original implementation guide](../Commerce-Data-Hub-Implementation.md).

## Baseline as of December 13, 2026

- At commit `59f6c82`, the project already includes the Orders API + Refunds CSV -> raw -> staging -> marts flow, writer lock, checkpoints, 14 SQL checks, 6 BI queries, and the 3-order hand-checked fixture.
- Passed 12/12 tests across `test_core`, `test_generate`, and `test_http_client` on Python 3.12.14. The PostgreSQL integration suite covers initial load, rerun, late refunds, rollback, and version conflicts. That review session had not yet re-run the integration suite or verified the Metabase UI end-to-end. [Current integration tests](../tests/test_integration_db.py)
- The [case study](CASE_STUDY_EN.md) already documents loading 10,000 orders and 903 refunds, followed by 5 more refunds. Use fixed seeds when re-benchmarking so each measurement starts from an identical state.

## Schedule and Execution Order

Estimated **31–45 hours for one engineer** familiar with Python, SQL, and Docker (roughly 3–4 weeks at 12 hours/week). Estimates below reflect expected effort rather than measured durations.

| Milestone | Priority | Effort | Deliverable | Dependencies |
|---|---|---:|---|---|
| 1. Isolated test DB verification | P0 | 4–6h | Clean-checkout CI running unit and DB suites | Start immediately |
| 2. Missing sources & publication errors | P0 | 10–14h | Accurate sync status, preserved checkpoints, and recovery | Milestone 1 for DB cases |
| 3. Reporting-dimension reconciliation | P1 | 7–10h | Catch monetary or order misallocation across date, channel, SKU | Milestone 1; align timestamps with Milestone 2 |
| 4. Three-page Metabase acceptance | P1 | 6–9h | Reader-role dashboard with reproducible setup guide | Build in parallel with M3; finalize numbers after M3 |
| 5. Benchmark & demo handoff | P1 | 4–6h | Reproducible benchmark table, case study, demo video | Finalize after Milestones 2–4 |

### Milestone 1 · Run the Test Suite Safely on a Clean Checkout

1. Fix the reset logic in [integration tests](../tests/test_integration_db.py). Tests currently run `DROP SCHEMA ... CASCADE` on whatever database `TEST_DATABASE_URL` points to. Using PostgreSQL 17 and a disposable CI database, inspect the active database name before resetting. Verify the refusal path using a second database with a sentinel table to confirm data remains untouched.
2. Add a pull-request workflow separating the Python 3.12 unit suite (12 tests) from `tests.test_integration_db` on PostgreSQL 17. Provision reader privileges in the test environment matching Compose. Integration tests spin up the mock API and copy fixtures into a temporary directory.
3. **Acceptance:** a clean-checkout CI run whose logs prove the lifecycle suite executed, DB connection failures fail the job, and the test role can reset only the test database. Document the equivalent local commands in the README.

### Milestone 2 · Protect Published Data When Sync Fails

1. **Distinguish missing sources from empty sources.** The mock API currently builds an empty snapshot when `orders.json` is missing, and the CSV reader returns an empty list when `refunds.csv` is missing. Make the API report not-ready when the snapshot is missing and fail sync if the CSV is missing or has an invalid header. Keep 0 orders in a window and a header-only valid CSV as valid inputs. Document restarting the mock API after replacing snapshots. [Mock API](../commerce_hub/mock_api.py) · [Pipeline](../commerce_hub/pipeline.py)
2. **Complete per-stage error handling.** After creating a run row, audit error branches during raw persistence, SQL checks, and publication. Whenever the DB is reachable, record `run_id`, stage, final status, and finish time. Specify how an interrupted `running` attempt is detected and finalized when the next writer acquires the lock. Verify lock-then-schema-init ordering on fresh DBs.
3. **Tighten the version contract.** Add test cases for same ID + same `updated_at` + different payload within batches containing newer revisions; reversing input order must still catch conflicts. Verify two orders sharing an `item_id` are rejected prior to upsert under global item uniqueness. [Version selection](../commerce_hub/core.py) · [Data contract](../Commerce-Data-Hub-Implementation.md)
4. **Acceptance:** on a temporary DB, capture checkpoint and metrics before each failure test. Missing sources, orphan refunds, over-refunds, duplicate IDs, or publication failures must keep staging and checkpoint at the last successful run. Two overlapping syncs allow only one publisher. After fixing sources and rerunning successfully, each raw version retains a single `first_seen_run_id`, and `updated_at = upper` rows publish on the subsequent run.

### Milestone 3 · Prove KPI Accuracy at User-Facing Grain

1. Expand `check` for dataset acceptance. Currently `check` reconciles only present files and compares only aggregate totals from Python. Report explicitly which SQL checks, manifest checks, and sources ran. Acceptance mode for the 10,000-order set must report missing sources or required manifest fields while preserving standalone SQL checks and the 3-order fixture flow. [Check command](../commerce_hub/pipeline.py) · [Reference calculator](../commerce_hub/core.py)
2. Reconcile keys and values in both directions for `mart.daily_sales` (Vietnam event date / channel / currency), `mart.daily_order_cohorts` (Vietnam paid date / channel / currency), and `mart.product_sales` (adding SKU) down to exact cents. For AOV and refund rates, verify numerators, denominators, and rounded display values against the exact source snapshot and run cutoff.
3. **Acceptance:** pass the fixture and intentionally inject a wrong date or channel into a test DB; totals still sum identically, yet `check` must identify the mismatched key and delta. The base fixture yields **USD 48** merchandise, **USD 6** refunds, **USD 42** net; adding the lifecycle USD 4 refund leaves **USD 38** net. Verify both event day and original order cohort. [KPI reference](KPI_DEFINITIONS.md)

### Milestone 4 · Provision and Verify the Metabase Dashboard

1. Pin the verified Metabase version in Compose. Wire `READER_PASSWORD` into `hub_reader` provisioning and test with a custom password on a fresh volume. Test all six queries through the actual Metabase reader account. [Compose](../docker-compose.yml) · [DB init](../docker/init-db.sql)
2. Build **Sales Overview**, **Orders & Products**, and **Data Operations** from the [six SQL queries](../dashboard/). Bind event date to Sales Overview and paid date to Orders & Products. Test every card under `all`, `web`, `marketplace`, and an empty date range. Data Operations must display the latest successful publication alongside the latest attempt, quarantine count, and reconciliation diffs.
3. **Acceptance:** on a fresh Metabase app DB following the handoff guide, selecting 2026-10-02 on Sales Overview shows **−USD 6**, selecting cohort 2026-09-30 shows post-refund AOV **USD 12**, and an empty range displays no AOV when the denominator is zero. After a failed run, Data Operations must clearly show which successful run business metrics still reflect.

### Milestone 5 · Re-Measure and Package the Portfolio

1. Generate data in a separate test directory with seed `20261213`. Benchmark full load of 10,000 orders, unchanged rerun, and 5 added refunds. Record software versions, CPU/RAM, cache state, fetched counts, new raw versions, and published counts. Separate in-pipeline execution from full Compose wall time across three trials from equivalent initial states, reporting median and range.
2. If rerun duration impairs demos or expected schedules, profile staging reads, CSV scanning, row-wise raw writes, and mart queries before optimizing only the dominant bottleneck, verifying before/after numbers on identical inputs.
3. **Handoff acceptance:** complete one end-to-end README walkthrough from a clean checkout. Save the benchmark table with commit SHA, screenshots of all three pages, and a short demo video covering load -> rerun -> late refunds -> invalid-batch rejection. The video should show `new_raw=0` on rerun, KPI updates after late refunds, and checkpoint preservation after rollback. Update the [case study](CASE_STUDY_EN.md) with numbers from the exact demonstrated commit.

## Post-Handoff Extensions

| When the need arises | Next step | Decision criterion |
|---|---|---|
| Pilot store with authorized source access | Build one real order connector defining pagination, versioning, and >48h backfills | Reconcile one full period against store exports before scheduling |
| Dedicated stakeholder for scheduled reports | Add sync schedule, failure/staleness alerts, and runbooks | Agree on cadence and alert recipients; rehearse a failure and recovery |
| Need to reproduce closed-period figures | Design publication-keyed reporting snapshots | Prove side-by-side inspection of closed snapshots vs latest late refunds |

**Immediate first deliverable:** a PR guarding database resets and enabling the current suite in CI, establishing a clean baseline for all subsequent milestones.
