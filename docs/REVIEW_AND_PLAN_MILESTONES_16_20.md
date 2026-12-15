# Commerce Data Hub · Post-PR #15 Review & Milestones 16–20 Plan

December 15, 2026 · Branch `main` at [06a9c74](https://github.com/tnh4522/commerce-data-hub/commit/06a9c7467e816a2bb58eb0d84b5dde318ad609cb)

**Recommended start: Milestone 16.** Appending a verbatim duplicate of the first order to the 10,000-order file causes the mock API to reject serving data, yet strict acceptance checks still report `CURRENT` on that same file. This can happen immediately during export concatenation without touching PostgreSQL.

Portfolio deliverables already demonstrate end-to-end ingestion through three Metabase pages, tests, recovery, and benchmarks. Before real-world adoption, make reconciliation reliable enough to decide cleanly between continuing syncs, halting writes, or backfilling. These milestones keep the single synthetic store, USD, and Vietnam reporting dates.

## 1. Evidence Scope and Limits

- Cross-checked the [implementation guide (esp. Sections 3–9)](../Commerce-Data-Hub-Implementation.md) against `COMPLETION_PLAN.md`, `REVIEW_AND_PLAN_MILESTONES_6_10.md`, and `REVIEW_AND_PLAN_MILESTONES_11_15.md`, inspecting PRs #1–#15, Python code, schemas/migrations, SQL checks, reports, provisioning, Docker, CI, tests, and operations docs.
- [CI #15](https://github.com/tnh4522/commerce-data-hub/actions/runs/49348388272) succeeded on `b7b5354` (identical tree post-merge). Re-ran `python -m tests.run_suite unit` and `python -m tests.run_suite integration` from a clean `main` extract in isolated Docker: **35/35 unit and 39/39 integration passed**, including the reset-guard sentinel test. Diagnostic cases C1–C6 below ran outside those 74 tests on fresh isolated DBs.
- Inherited the [Metabase recovery drill](RECOVERY.md) and [9 benchmark runs](benchmarks/m15.csv) at `4de155a` (only README, docs, and CSVs changed afterward). This review re-ran the 10k load and SQL checks, without re-recording video, re-running Metabase UI, re-running 9 benchmarks, or testing a live store; new dashboard conclusions rely on direct SQL inspection.

## 2. Status Against Plan

| Merged milestone | Verified evidence and completion | Follow-up items |
|---|---|---|
| 1 · Test safety | [Two PR jobs](../.github/workflows/tests.yml), temp DB, dedicated CI role, and [reset guard](../tests/check_reset_guard.py) passing. | Keep 2 jobs; test BI read role separately from pipeline writer role. |
| 2 · Publication | [Writer lock, raw, rollback, checkpoint](../commerce_hub/pipeline.py), missing sources, SQL errors, interrupted runs, exclusive cutoff. | C2 shows the writer can accept a checkpoint drifted from runs. |
| 3 · KPIs | [Fixture](KPI_DEFINITIONS.md) gives 4,800 − 600 = 4,200 cents (3,800 after +400); verified by VN date, channel, cohort, SKU, AOV, rates, rounding. | C3 still passes totals when individual staging columns drift. |
| 4 · BI | [Six queries](../dashboard/), 3 tabs, 14 cards; API tests −USD 6 day, USD 12 AOV, channel filters, empty range. | C2 and C6 affect publication state display and reader permissions. |
| 5 · Portfolio | [Case study, screenshots, 47s video](CASE_STUDY_EN.md) and [benchmarks](BENCHMARK.md). | Rerun evidence exists in CSV/case study; verify `new_raw=0` frame visibility explicitly. |
| 6 · A1–A4 | Blocks invalid paid timestamps, out-of-window pages, backwards checkpoints, and [invalid SQL check lists](../commerce_hub/quality.py). | Guard checkpoint-to-run alignment when reading back. |
| 7 · A5 | [Generator](../commerce_hub/generate.py) refuses overwrites with atomic temp staging; [isolated demo](../scripts/demo.ps1). | Files must remain stable during reads; PostgreSQL cannot lock external files. |
| 8 · A6–A8 | [Migration 004](../sql/004_accepted_history.sql) persists accepted versions, item owners, invalid observations, unverified legacy markers. | C4 distinguishes missing evidence from conflict-free verification. |
| 9 · Freshness | [Reconciliation](RECONCILIATION.md) separates checkpoint, snapshot, history, and >48h backfill steps. | Post-run checks detect skipped rows in C2, yet a drifted checkpoint already advanced. |
| 10 · BI handoff | [Metabase API script](../tests/metabase_demo.py) covers double provisioning, run-4 failure, run-5 recovery, restarts. | Milestone 15 added fresh-volume restore validation. |
| 11 · B1, B8 | [HTTP tests](../tests/test_http_client.py) cover 501 IDs, page edges, repeated cursors, retries, snapshot errors, contextual validation errors. | C1 shows `check`'s file parser differs from the API store. |
| 12 · B2, B7 | Full-history conflict detection, JSON output, `--require-current`, per-run audit recording. | C1, C3, C4 can still report `CURRENT` when evidence is incomplete. |
| 13 · B3 | [Atomic line moves](ACCEPTED_HISTORY.md) covering success, rejection, SQL failure, retry. | C5 occurs when order and refund line-move revisions straddle a cutoff. |
| 14 · B4–B6 | [SQL](../sql/003_quality_checks.sql) validates cohort and SKU keys, check names, SKU labels, line names. | C3 omits unit price and discount detail checks. |
| 15 · Handoff | [Suite runner](../tests/run_suite.py) discovers tests; [benchmark](../scripts/benchmark.py) checks seeds/hashes; full DB/source/history/dashboard restore rejects corrupted dumps. | Tested only with paused writers; still lacks formal RTO/RPO targets. |

**Regression baseline.** Seed `20261213`: 10,000 orders, 903 refunds, 86,270,000 net cents (86,250,150 after 5 late refunds); all 3 reruns report `new_raw=0`. Startup measured separately at 6.269 s; Compose medians are 13.475 / 3.769 / 3.455 s for full load, rerun, and late refunds ([Milestone 15 table](BENCHMARK.md#milestone-15-verification) lists internal times and ranges; variations vs Milestone 10 are inconclusive). Backup took 1.913 s; API-verified restore took 72.758 s with cached images.

## 3. Six Verified Diagnostic Findings

Tested on PostgreSQL 17.12 with fresh DBs per group. Unless noted, copied [fixture orders](../fixtures/three_orders_orders.json) and [refunds](../fixtures/three_orders_refunds.csv) to `orders.json` / `refunds.csv`, loaded with `upper_override=2026-10-05T00:00:00Z`, and restarted the mock API after JSON edits. Times are October 2026 UTC, verified with `run_check(..., require_current=True)`. C2–C4 inject DB anomalies directly (not observed from normal pipeline execution).

### C1 · One File Yields Two Conclusions

Loaded seed at `2026-12-15T00:00:00Z`, kept the manifest, and appended a duplicate copy of `ORD000001` to `orders.json`. [Mock API](../commerce_hub/mock_api.py#L36) raised `DUPLICATE_ORDER_ID`, yet [reconciliation](../commerce_hub/reconciliation.py#L229) with `acceptance=True, require_current=True` returned `passed=true`, `eligible=10001`, `CURRENT`, 86,270,000 cents, and 14/14 checks (also reproducible on the 3-order fixture). [Version selection](../commerce_hub/core.py#L461) collapsed duplicates by ID before manifest totals checked post-dedup counts; only the benchmark script caught it separately.

### C2 · Drifted Checkpoint Can Skip Valid Edits

Changed `last_successful_upper` from Oct 5 to Oct 9 while keeping run 1. [Check](../commerce_hub/pipeline.py#L622) rejected the run as `UNKNOWN`, yet [Data Operations SQL](../dashboard/05_data_operations_runs.sql#L58) still reported run 1 published with `14/14 passed`. Updating order 2 from 1,000 to 1,100 cents on Oct 6 caused the [writer](../commerce_hub/pipeline.py#L296) (looking back 48h from Oct 9 to `[Oct 7, Oct 10)`) to fetch 0 orders, succeed at Oct 10 with 4,200 cents, and force `check` to report `DRIFT` until `--full` restored 4,300 cents. A 1-hour cutoff drift was enough to split dashboard and check verdicts.

### C3 · Stored Hash Alone Does Not Prove Staging Columns Match

- Editing `stg.orders.updated_at` on order 2 to Oct 30 while keeping the old hash still passed [version check](../commerce_hub/reconciliation.py#L97) as `CURRENT`; a +100-cent source fix at 04:00 Oct 5 loaded on Oct 6 read 3 orders, saved 1 raw, yet published 0 orders because [sync compares against staging timestamps](../commerce_hub/pipeline.py#L370), triggering a 100-cent drift that `--full` alone could not fix.
- Editing `ITM0000001` unit price and discount from 1,000/200 to 1,100/400 cents leaves line merchandise at 1,800 cents; [line check](../commerce_hub/reconciliation.py) still passed all 14 checks, 4,200 cents, and `CURRENT` because direct checks only inspected key, SKU, and name.

### C4 · Missing Lineage Evidence Still Reports `history_status=PASS`

Deleted in turn `ITM0000002` ownership, `ORD000002` accepted version, and `ORD000001` raw record (restoring each row before the next case). All three returned `history_status=PASS`, `CURRENT`, and 4,200 cents because the [history query](../commerce_hub/history.py#L34) flags conflicts on matching rows rather than verifying complete backward lineage from staging.

### C5 · Order Publishes Before Eligible Refund Line Move

Kept order 1 at 1,800 cents split into original 1,000 and `NEW` 800 (qty 1, zero discount) at 01:00 Oct 5, with `REF000001` (600 cents) moving to `NEW` at 00:00 Oct 6. Syncing at 00:00 Oct 6 published 1 order, 0 refunds, 1 pending refund (`check` returned `UNKNOWN`), while `--full` on Oct 7 and 8 failed the [same-batch rule](../commerce_hub/pipeline.py#L383) because the order was no longer new. Re-emitting the order with `updated_at` 01:00 Oct 8 and syncing Oct 9 published the move cleanly at 4,200 cents (`new_raw=0` on rerun). Production requires source re-emission rather than DB edits.

### C6 · BI Reader Privileges Exceed Card Requirements

On a fresh cluster, `has_schema_privilege` showed `hub_reader` lacked `USAGE` on `raw`, yet `has_column_privilege` returned true for `stg.orders.customer_id` and `ops.quarantine.raw_payload`, and the [schema](../sql/001_schema.sql#L128) granted default privileges on future tables. No real PII exists here, yet BI viewing needs must be separated from operator audit needs prior to live data.

## 4. Implementation Roadmap

Estimates assume one familiar engineer (code, tests, docs, verification; excluding reviews/access). P0 precedes automated sync/check decision-making; P1 precedes live-data trials. One PR per milestone.

| Milestone | Priority | Hours | Dependencies | Exit criterion |
|---|---|---:|---|---|
| 16 · Unified snapshot contract | P0 | 6–9 | `main` after #15 | C1 blocked identically by API and check |
| 17 · Checkpoint & publication guard | P0 | 9–13 | 16 | C2 and timestamp C3 cannot skip source edits |
| 18 · Field & lineage verification | P0 | 12–17 | 16–17 | Missing C3/C4 evidence blocks certification |
| 19 · Cross-cutoff order/refund moves | P1 | 8–12 | 17–18 | C5 retries safely once both revisions are eligible |
| 20 · BI access cutover & handoff | P1 | 10–15 | 17–19 | C6 locks down privileges; restore & benchmarks verified |
| **Total** | | **45–66** | | **~4–6 weeks at 12 hours/week** |

### Milestone 16 · Single Rule for Order Snapshots

Suggested branch: `codex/milestone-16-snapshot-parity`. Start by adding C1 to `tests/test_integration_db.py` and proving failure first.

1. **1–2 hours.** Specify full order snapshots as having one row per normalized ID while keeping multi-version support for `--changes` and `refunds.csv` (preserving historical conflict detection even alongside valid newer rows).
2. **3–4 hours.** Extract structure, key, and duplicate checks into [orders_contract.py](../commerce_hub/orders_contract.py), shared by the mock API and snapshot check before cutoff filtering. Preserve same-version hash conflicts; emit error code, ID, row count, distinct ID count, and scope in JSON/CLI/`--record` while keeping independent SQL checks running.
3. **2–3 hours.** Test verbatim duplicates, padded IDs, differing timestamps, same-timestamp hash conflicts, duplicates outside window, rows near 500/501, reversed order, fixture, seed, missing files, `--changes`, and `--sql-only`.

**Acceptance.** C1's 10,001-row file exits 1 without `CURRENT`; removing the duplicate restores 86,270,000 cents with staging/history/checkpoint untouched. **Rollback** to prior image and validate uniqueness via mock before trusting `check`.

### Milestone 17 · Resume Only from Proven Publication Points

1. **2–3 hours.** Share one publication guard across [writer, check](../commerce_hub/pipeline.py), and [Data Operations](../dashboard/05_data_operations_runs.sql): referenced `run_id` must exist, succeed, match `window_upper`, and be the latest successful run even on ties, distinguishing empty fresh DBs from checkpoint-less populated DBs.
2. **4–6 hours.** Validate under the writer lock before window math, checking staging timestamps/hashes against accepted history and enforcing `updated_at < published_upper`. Halt incremental and `--full` syncs rather than auto-healing corrupted states, logging diagnostic IDs/bounds and surfacing invalid markers separately from latest run checks on the dashboard.
3. **3–4 hours.** Test C2, C3, missing checkpoints, failed/stale run pointers, tied cutoffs, failed runs after successes, concurrent attempts, SQL, and Metabase API. Document pausing writes, verifying against good backups, and backfilling.

**Acceptance.** Failed guards never advance checkpoints; after recovery, a +100-cent edit publishes once (4,300 cents) with zero new raw on rerun. **Rollback:** keep writes paused on suspect DBs, revert image/cards, and resume only after independent checkpoint verification.

### Milestone 18 · Verify Staging Fields and Version Lineage

1. **4–5 hours.** Extend [reconciliation](../commerce_hub/reconciliation.py) across orders, items, and refunds comparing normalized business fields (status, timestamps, keys, quantity, price, discount, shipping, tax, totals), separating field diffs from KPI diffs and capping output examples to IDs and field names.
2. **4–6 hours.** Add batch lineage checks from staging back through [accepted history](../commerce_hub/history.py), runs, raw records, and item owners (handling rejected first-observations and trimmed legacy IDs while preserving [migration 004](../sql/004_accepted_history.sql) legacy markers). Pending revisions need no history; insufficient privileges or legacy gaps yield `UNKNOWN`, while missing mandatory evidence fails clearly.
3. **4–6 hours.** Test each C3–C4 anomaly with restoration back to baseline, offsetting multi-line edits, non-succeeded refunds, SKU labels, pending rows, retired item owners, and restricted read roles; measure query count and latency on 10k orders to avoid N+1 queries.

**Acceptance.** No `CURRENT` on field drift or missing mandatory lineage; valid data passes and KPIs aren't falsely marked failed due to restricted raw access; history is never fabricated from raw. **Rollback:** revert image while preserving diagnostics and restoring missing data from verified backups.

### Milestone 19 · Avoid Half-Published Known Line Moves

1. **2–3 hours.** Add C5 beside the [same-batch order test](../tests/test_integration_db.py#L775), covering kept/replaced old lines, boundary/pre-boundary refunds, multi-refund orders, and edited/dropped pending CSV lines while preserving single-order refund ownership and never inferring deletes.
2. **3–5 hours.** Reject the batch pre-write when a pending CSV move affects an item on an order version about to publish, logging IDs and the target cutoff timestamp while ignoring pending amounts, brand-new refunds, or canceled pending moves. Document upstream re-emission if the order already published.
3. **3–4 hours.** Test post-cutoff retry (incremental and `>48h` `--full`), post-move SQL errors, cross-order moves, over-refunds, conflicting move timestamps, and deferral impact on unrelated orders.

**Acceptance.** On C5, run 1 preserves checkpoint and old staging while saving raw observations; once both revisions pass cutoff, rerunning the unchanged sources publishes one order and one refund at 4,200 cents with old ownership and one `NEW` reference (`new_raw=0` on rerun). **Rollback:** hold line-move batches, revert image, and request source re-emission.

### Milestone 20 · Separate BI Access and Re-Verify Handoff

1. **3–5 hours.** Inventory columns required by the 6 queries and 14 cards; introduce aggregate views for operations (allowlisted error codes only) and reconciliation; replace [broad grants](../sql/001_schema.sql#L128) with least-privilege views (including existing and default privileges on old volumes); separate dashboard reader from operator audit checker and update README/tests using `hub_reader`.
2. **4–5 hours.** Verify privileges across fresh, upgraded, and restored DBs directly as `hub_reader`: test all 6 queries, filters, ops cards, and [recovery drill](../scripts/recovery.ps1) via API before reprovisioning, plus negative tests on `customer_id`, raw, quarantine payloads, newly created tables, and writes; verify IDs, history, totals, and clean logs.
3. **3–5 hours.** Re-measure startup, 3 × 3 syncs, check time, and recovery on one SHA; archive CSVs, specs, cache state, medians, and ranges; update [case study](CASE_STUDY_EN.md), `new_raw=0` demo footage, and cutover/recovery runbooks.

**Acceptance.** Dashboard role reads all cards while blocked from C6 columns; demo preserves 86,270,000 -> 86,250,150 cents, run-4 rejection keeping run 3, and run-5 recovery across 14 cards with 0 cent drift. **Rollback:** keep existing connections alive during testing, back up grants beforehand, and revert views/roles/images if any card fails.

## 5. Closing Standards and Open Decisions

- Branch `codex/` from updated `main` with pre-fix reproducers and post-fix verification; open draft PRs and wait for both CI jobs on final SHA against the 35 unit + 39 integration baseline (never skipping reset checks; Docker/isolated DBs only).
- Test schema/grant migrations twice on fresh DBs and legacy copies with rollback and total verification; compare staging/raw/owners/history/checkpoints/runs/SQL before and after failures; record SHA-pinned API evidence for BI changes; never cite `passed=true` alone as whole-source proof.
- **Real connector:** needs pilot store, read privileges, mutation/deletion contracts, stable cursors, and a period reconciliation export; test in an isolated DB because API responses alone cannot prove completeness.
- **Scheduling & alerting:** needs owner, SLA, recipients, RTO, and RPO; test `sync -> check --require-current --record` handling pending, unverified, drifted, and disconnected states before enabling alerts.
- **Closed-period reporting:** requires publication-level snapshots or cross-card consistency; test side-by-side 86,270,000 and 86,250,150 cent queries during live syncs and size storage/retention since raw history is not a per-run report copy.
