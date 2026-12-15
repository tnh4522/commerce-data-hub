# Commerce Data Hub · Post-MVP Review & Milestones 6–10 Plan

December 14, 2026 · [main at ee9ece9](https://github.com/tnh4522/commerce-data-hub/commit/ee9ece9aa9f0ad1f3c7ebcf3c6681fe85257813e) · [Original Design, Section 9](../Commerce-Data-Hub-Implementation.md#9-completion-criteria)

**Conclusion.** The current build is ready to demonstrate the Data Integration, SQL, and BI pipeline on synthetic data. Before running on a schedule, prioritize closing three incorrect-publication paths involving timestamps, check contracts, and version history. Protect local user files before the next demo run. Select a real e-commerce source only once authorized API access and an independent export exist for reconciliation.

**Recommended decision.** Deliver Milestone 6 first, split into two small PRs. If limited to two weeks at 12 hours/week, target Milestones 6–7 and re-evaluate after Milestone 8 before investing in operations tooling.

## 1. Evidence Scope and Verification Level

Reviewed the original implementation guide, the local `docs/COMPLETION_PLAN.md`, README, KPI contract, Python modules, SQL scripts, Docker and CI configurations, fixtures, tests, Metabase provisioning code, benchmarks, and demo materials. The earlier local completion plan existed untracked on disk; milestones below are proposed next steps not yet implemented.

- [PR #5 CI](https://github.com/tnh4522/commerce-data-hub/actions/runs/49267204622) passed 13 unit and 13 PostgreSQL 17 integration tests. The merged tree matches branch tip `f89a6eb`.
- On a clean export of `ee9ece9`, re-ran all 25 tests via `unittest discover` and separately executed the [reset guard check](../tests/check_reset_guard.py) under `commerce_ci`; all 26 checks passed. Boundary probes in Section 3 used an isolated PostgreSQL 17 cluster and synthetic payloads.
- Performance figures and screenshots below come from the [benchmark](BENCHMARK.md) and [delivered case study](CASE_STUDY_EN.md). This review did not re-measure timings or click through every Metabase UI filter; CI tests card queries directly against PostgreSQL.

## 2. Comparison Against Initial Plan

| Merged milestone | Design criterion | Current evidence | Remaining gaps |
|---|---|---|---|
| [1 · CI & reset guard](https://github.com/tnh4522/commerce-data-hub/pull/1) | Clean-machine handoff | Two-job [workflow](../.github/workflows/tests.yml). Verifies active DB name; sentinel table untouched on wrong DB. | Dataset generator lacks equivalent overwrite protection. Explicit CI module list must be updated manually for new test files. |
| [2 · Recovery](https://github.com/tnh4522/commerce-data-hub/pull/2) | Reruns, financial errors, API, late arrivals | [Lifecycle suite](../tests/test_integration_db.py) covers lock, missing source, window boundary, quarantine, rollback. [HTTP suite](../tests/test_http_client.py) tests pagination, repeated cursors, bounded retries. | Need tests for API rows outside window, backwards clocks, and multi-run version conflicts. |
| [3 · Reconciliation](https://github.com/tnh4522/commerce-data-hub/pull/3) | Verified dataset, timezones, money, SQL | [Fixture](KPI_DEFINITIONS.md) yields USD 48 - 6 = 42, then 38 after late refund. [Reconciliation](../commerce_hub/reconciliation.py) catches wrong dates/channels even with equal totals. | Both sides share normalization rules and could accept invalid payment timestamps. Missing validation for the 14 SQL check names. |
| [4 · BI](https://github.com/tnh4522/commerce-data-hub/pull/4) | Labels, grain, filters | [6 queries, 14 cards, 3 pages](../dashboard/provision.py) via `hub_reader`. Event day 2026-10-02 shows −USD 6; cohort 2026-09-30 shows AOV USD 12. | Need repeatable Metabase API verification on a fresh app DB. Should surface data age and pending row counts. |
| [5 · Portfolio](https://github.com/tnh4522/commerce-data-hub/pull/5) | 10k orders, demo, case study, documented benchmark | [47s video](demo/commerce-data-hub.mp4), 3-page screenshots, [before CSV](demo/baseline.csv), [after CSV](demo/measurements.csv). All 18 benchmark runs passed acceptance. | Measured on running services with fresh DBs per trial; lacks full cold-start or live store load measurements. |

**Regression baseline.** Seed `20261213`, 10,000 orders, 8,509 paid orders. Loading 903 refunds then rerunning yields `new_raw=0`. Appending 5 refunds via seed `9999` lowers net sales from USD 862,700.00 to USD 862,501.50. Invalid batch preserves run 3 and its cutoff. In the 10k demo, failure comes from a pending order; on the 3-order fixture, the same file triggers an over-refund error.

Post-optimization Compose medians for full load, rerun, and late refunds are 13.223 / 2.830 / 2.791 s. Compare only under identical hardware, cache state, and methodology; never enforce these local timings as hard GitHub Actions thresholds.

## 3. Reproduced Findings

Dates below are in 2026 using the [3-order orders fixture](../fixtures/three_orders_orders.json) and [refunds fixture](../fixtures/three_orders_refunds.csv) on disposable DBs, passing `upper_override` to `run_sync` for time-based cases. Fault-injected API/SQL cases highlight contract-violation behavior; no published demo data errors were observed.

| ID | Reproduction | Behavior on `main` and impact | Location |
|---|---|---|---|
| A1 | Set `ORD000003` paid date to Nov 1, updated Oct 7, cutoff Oct 8 | Publishes 2,000 cents on Nov 1; fixture `check` still passes. Can recognize future revenue. | [Normalize](../commerce_hub/core.py#L210), [SQL](../sql/003_quality_checks.sql#L34) |
| A2 | Mock API page returns order updated Dec 1 under Oct 5 `upper` | Order enters staging. Unit probe also shows full pages missing `next_cursor` or with `0` end pagination cleanly. | [HTTP](../commerce_hub/http_client.py#L106), [Merge](../commerce_hub/pipeline.py#L315) |
| A3 | After Oct 7 success, run `--full` with Oct 6 system clock | Checkpoint moves backwards one day while staging keeps newer versions; reporting period loses consistency. | [Window](../commerce_hub/pipeline.py#L267) |
| A4 | Supply SQL copy returning valid column types with 0 rows via `sql_dir` | Sync succeeds and `check` reports SQL PASS with zero checks run. (Current SQL still emits 14 rows.) | [Publish](../commerce_hub/pipeline.py#L453), [Read](../commerce_hub/pipeline.py#L529) |
| A5 | Place sentinel `orders.json` in target dir and call `generate_dataset` | Overwrites sentinel immediately. `add-late-refunds` also replaces CSV and manifest in two separate steps. | [Generator](../commerce_hub/generate.py#L174) |
| A6 | Send same refund with 600 cents at 05:05 UTC, 700 at 05:07, then 800 at 05:05 on Oct 2 | Run 3 succeeds; staging keeps 700 while raw holds two hashes for 05:05. Historical conflict is ignored. | [Version picker](../commerce_hub/core.py#L423), [Current state](../commerce_hub/pipeline.py#L123) |
| A7 | Replace `ITM0000002` on order 2, then assign `ITM0000002` to order 3 in a later sync | Pipeline accepts new owner. Global item uniqueness fails once an item leaves staging. | [Ownership](../commerce_hub/core.py#L444), [Upsert](../commerce_hub/pipeline.py#L377) |
| A8 | Send same refund with `updated_at=not-a-time` across two runs with different `upper` | Both runs reject properly, yet raw creates two rows for one hash by substituting `upper`. | [Raw write](../commerce_hub/pipeline.py#L202) |

**Bugs vs. design limits.** Currently the [mock API](../commerce_hub/mock_api.py) filters by window while the client trusts returned rows. CSV is rescanned completely; rows equal to `upper` are saved in raw for the next run. A passing checkpoint `check --acceptance` does not prove every new source row is published yet, which is why the [benchmark script](../scripts/benchmark.py) also checks published counts and full-manifest net sales.

## 4. Proposed Roadmap

P0 fixes are required before trusting subsequent publications or running demos near existing data. P1 completes consistency and operability. Estimates assume one engineer familiar with Python, PostgreSQL, and Docker, covering tests, code, and docs (excluding review and access wait times).

| Milestone | Priority | Hours | Dependencies | Exit criterion |
|---|---|---:|---|---|
| 6. Block invalid timestamps or missing checks | P0 | 10–14 | Current `main` | A1–A4 blocked while valid data still publishes |
| 7. Safe, reproducible demo execution | P0 | 6–9 | Independent | A5 blocked; existing files and services untouched |
| 8. Enforce version contract across runs | P1 | 12–18 | 6 | A6–A8 covered by tests and DB upgrade path |
| 9. Freshness checks and backfilling | P1 | 9–14 | 6, 8 | Distinguish pending rows from truly missed rows |
| 10. BI verification and ops handoff | P1 | 9–13 | 7, 9 | Re-provision Metabase and rehearse failure/recovery |
| **Total** | | **46–68** | | **~4–6 weeks at 12 hours/week** |

### Milestone 6 · Guard Publication Boundaries

**PR 6A · Timestamp and API pagination bounds, 6–8 hours.** Suggested branch: `codex/milestone-6-publication-window` from `main`.

1. Add tests reproducing A1–A3 in [core tests](../tests/test_core.py), [HTTP tests](../tests/test_http_client.py), and [DB tests](../tests/test_integration_db.py) using frozen UTC cutoffs and valid baselines before each fault.
2. Enforce `created_at <= paid_at <= updated_at` for paid orders in Python and SQL checks. Before adding DB constraints, query legacy volumes for violations instead of rewriting revenue dates.
3. Verify each returned order lies within `[lower, upper)`, `(updated_at, order_id)` increases strictly across pages, and cursor types match the mock contract. Require `next_cursor` on every page (`null` for final page). Test shared timestamps, missing/repeated/bad-type cursors, and out-of-window orders; contract errors halt before publication.
4. Compare `upper` against checkpoint even on `--full`, rejecting backwards cutoffs while logging both timestamps and permitting same-second reruns with exclusive upper bounds. Keep CSV `== upper` waiting for the next run.

**PR 6B · Validate complete check contract, 4–6 hours.** Share one versioned list of expected check names across `run_sync` and `run_check`. Require all 14 distinct names, valid result fields, and `passed` matching `failed_count = 0`. Separate structural check-contract failures from business check failures while preserving failing check names and counts.

**Acceptance.** Test 0, 13, 14 duplicate, wrong-named, `NULL`-valued, and 14-valid-with-1-failure outputs. All error cases exit non-zero and leave staging, checkpoint, and KPIs unchanged while marking the run with final status and reason. Fix the source and rerun once to pass all 14 checks and 10k acceptance. Keep the `sentinel` failure test exercising valid-contract business failures.

### Milestone 7 · Protect Dataset Files and Demo Environment

1. **Prevent overwrites, 2–3 hours.** In [CLI](../commerce_hub/__main__.py) and [generator](../commerce_hub/generate.py), check all three target paths before writing, refusing by default if any exists and suggesting an empty `--data-dir`. Any intentional overwrite option must target only the three generated files and require an explicit flag.
2. **Consistent writes, 2–3 hours.** Write into a staging directory, validate the manifest before promotion, verify the existing manifest before appending refunds, and guard CSV+manifest pairs on partial write failure. Document interrupted-write recovery.
3. **Isolated demo, 2–3 hours.** Add a PowerShell runner verifying repo root, failing on step errors, allocating an isolated Compose project and volumes, creating config only in the temp directory, using the [benchmark override](../scripts/benchmark.compose.yml) for internal services, picking an available loopback Metabase port, and tearing down only created resources.

**Acceptance.** Test with sentinel `.env`, `orders.json`, `refunds.csv`, and `manifest.json`; test wrong directory, write error, busy port, and rerun. Verify unchanged hashes on existing files and untouched unrelated containers/volumes. Complete the 4-step [README](../README.md) walkthrough in a fresh directory and register new tests in the CI unit suite.

### Milestone 8 · Persist Accepted History

1. **Design and migration, 4–6 hours.** Separate raw observations from accepted published versions, keying by source type, normalized ID, timestamp, accepted hash, and publishing run while preserving each `item_id`'s first owner. Index for batch lookup using a versioned migration supporting both new DBs and existing volumes.
2. **Validation and publication, 5–7 hours.** Compare incoming batches against accepted history before selecting latest versions, persisting accepted versions and item owners in the staging/checkpoint transaction. Quarantine same-ID/same-timestamp hash mismatches or item-owner reassignments. Older valid versions never overwrite newer published rows.
3. **Invalid raw rows and recovery, 3–5 hours.** Separate observation time from source timestamp for invalid dates, deduplicating by ID + hash while linking to each failed run so rejected payloads never permanently block valid fixes.

**Upgrade.** Backfill from current staging; `first_seen_run_id` may point to a failed run. Record unverified legacy entries separately and require verified snapshots to reconstruct missing pre-migration history. Test the migration twice on a copy, verify counts/cents, and rehearse rollback before upgrading live volumes.

**Acceptance.** Convert A6–A8 into multi-run tests for both orders and refunds. Historical conflicts fail even when newer versions exist; item owners stay immutable; duplicate invalid payloads produce one raw record and two run links. After rollback and source fix, valid data publishes while keeping original `first_seen_run_id`. Re-run the [benchmark](BENCHMARK.md) to measure batch history lookup overhead.

### Milestone 9 · Separate Pending Data from Missed Data

1. **Cutoff-aware reporting, 3–4 hours.** Extend [reconciliation](../commerce_hub/reconciliation.py) and CLI to report eligible, pending (`>= upper`), missing-in-staging, and hash-mismatched counts per source, separating checkpoint pass from full-snapshot currency and limiting whole-source comparisons to complete snapshots.
2. **Diagnostics and backfill, 4–6 hours.** Provide a read-only check listing drifted IDs and recommending `sync` or `sync --full` when orders are older than 48h. Only add targeted range extraction if full loads become measurably costly. Never infer deletions from missing CSV rows; late edits with older timestamps require newer upstream `updated_at`.
3. **Operations metrics, 2–4 hours.** Persist published order/refund counts per run, pending counts, audit outcomes, check timestamps, and checked run IDs, using unknown markers for legacy runs. Emit machine-readable JSON while keeping [benchmark runner](../scripts/benchmark.py) compatibility.

**Acceptance.** Append 5 refunds at `== upper`: observe 5 new raw, 0 published, 5 pending; next run observes 0 new raw, 5 published, 0 pending. An un-ingested order backdated >48h is flagged by ID, restored via `--full` to exact cents, and rerun produces zero duplicates. Delta inputs clearly report incomplete whole-source scope.

### Milestone 10 · BI Verification and Operations Handoff

1. **Metabase API testing, 4–6 hours.** Boot an empty app DB with the pinned image, run [provision](../dashboard/provision.py) twice confirming 1 dashboard, 3 tabs, and 14 cards without duplication, and test all 3 channels and empty date ranges via `hub_reader`. Keep on-demand to preserve lightweight PR CI jobs.
2. **Operations visibility, 3–4 hours.** Add latest `upper`, data age, pending rows, and matching audit status to [Data Operations](../dashboard/05_data_operations_runs.sql), distinguishing "not run" from "14/14 passed" and clearly labeling timezone and publication time vs cutoff time.
3. **Rehearsal, 2–3 hours.** Run load -> rerun -> late refunds -> invalid batch -> recovery from a clean checkout. Document `run_id` diagnosis, root cause, and verification steps, updating screenshots, video, case study, and benchmark numbers if outputs change.

**Acceptance.** Event day 2026-10-02 shows −USD 6, cohort 2026-09-30 shows AOV USD 12, empty range shows blank AOV. On 10k orders, invalid run 4 shows failed while run 3 remains published with zero mart diffs; run 5 becomes active after recovery, and restarting services preserves dashboard and figures.

## 5. General Milestone Closing Rules

- Branch from latest `main`; include a before-fix reproducer, regression tests, and rollback notes. Test DB changes on both fresh DBs and copied legacy volumes; never run resets outside the test DB.
- Both Python 3.12 and PostgreSQL 17 jobs must pass on the final commit with new tests visible in logs (26-test baseline; justify any consolidation).
- Monetary changes must verify both the 3-order fixture and 10k acceptance across dates, channels, SKUs, and integer cents. Performance changes must record both pipeline and Compose timings with per-trial CSVs.
- Rejection cases must capture pre/post checkpoints, staging, KPI totals, raw counts, and quarantine records, distinguishing pre-run errors from in-run errors and documenting post-fix recovery.
- After Milestone 8, if portfolio delivery remains the priority, Metabase API tests from Milestone 10 can precede Milestone 9 operations cards, though freshness cards still depend on Milestone 9 data.

## 6. Usage-Driven Extensions

These items sit outside the 46–68 hour roadmap; sequence numbers are for reference only and assume no pre-selected provider, alert channel, or retention policy.

| Direction | Entry condition | Initial scope | Exit criterion |
|---|---|---|---|
| 11 · Real store connector | Pilot store, read API access, status contract, and verification export | Clarify IDs, updates, pagination, rate limits, cancellations, refunds; map minimal fields into current contract in an isolated DB | Reconcile one period by order, date, channel, SKU; explain deltas; test mid-page disconnects and backfills; keep PII out of logs/demos |
| 12 · Scheduling & alerts | Report owner, SLA deadline, recipients, alert channel | Sequential sync + check, overlap guard, alert deduplication, least-privilege roles, backup/restore tests | Simulate broken source, stale data, DB loss, duplicate-alert suppression, and recovery matching checkpoint and cents |
| 13 · Closed-period reports | Requirement to query historical closed runs or cross-card snapshot consistency | Version reports by `published_run_id` across all cards; define retention | View USD 862,700.00 pre-refund and USD 862,501.50 post-refund side-by-side while new syncs run; measure storage before finalizing retention |

Keep scope to a single store until cross-store ID keys are settled. Defer dbt, forecasting, and major architectural changes until a measurable need or business decision justifies them.
