# Commerce Data Hub · Post-Milestone 10 Review & Milestones 11–15 Plan

December 14, 2026 · [main at 38cb755](https://github.com/tnh4522/commerce-data-hub/commit/38cb7557b99c730d0f08e6293726d9daa0d6750c) · [PR #10](https://github.com/tnh4522/commerce-data-hub/pull/10) · [Merged CI Run](https://github.com/tnh4522/commerce-data-hub/actions/runs/49324949547)

**Recommended decision.** The current build is ready for portfolio presentation using the verified dataset. Prior to testing real upstream sources, prioritize closing a conflict loophole across page boundaries and ensuring acceptance checks reflect publication history. Both issues reproduce on synthetic inputs; the standard demo dataset still reconciles to the cent.

**First deliverable:** Milestone 11 on branch `codex/milestone-11-snapshot-pagination`. Author the 502-row case in B1 first before fixing, keeping revenue math, connectors, and schedulers out of this PR.

## 1. Evidence Scope and Verification Level

- Cross-checked [original implementation guide (esp. Sections 3, 6, 7, 9)](../Commerce-Data-Hub-Implementation.md), `COMPLETION_PLAN.md`, and `REVIEW_AND_PLAN_MILESTONES_6_10.md` from data generation, API, CSV, pipeline, schema/migrations, reconciliation, BI SQL, Metabase, Docker, CI, documentation, and demo artifacts.
- **Fresh run on merged `main`.** Using `git archive`, Python 3.12, isolated PostgreSQL 17, and `commerce_ci`, all 49 tests passed in 44.605 seconds (PR #10 ran 22 unit + 27 integration matching `7b4b9ea`). Experiments B1–B8 below ran separately against disposable DBs and the mock API outside those 49 tests.
- **Inherited Milestone 10 evidence.** [Metabase demo](METABASE_HANDOFF.md) ran from clean `97cfc12` (followed only by docs/media updates), covering restarts, card IDs, and totals. This review did not re-record video, re-provision UI, or re-run benchmarks, and has not tested a live store.
- **Comparison baseline.** Seed `20261213`: 10,000 orders, 8,509 paid, 903 refunds, 86,270,000 net cents; +5 refunds via seed `9999` leaves 86,250,150 cents. [Nine benchmark trials](benchmarks/m10.csv) show medians of 10.950 / 0.765 / 0.933 s in-pipeline and 13.095 / 3.055 / 3.218 s with Compose across full load, rerun, and late refunds (warm local services; no full cold-start timing).

## 2. Status Against Initial Plan

All ten PRs have merged; status below assesses acceptance evidence and remaining gaps.

| Milestone | Verified evidence | Next items to address |
|---|---|---|
| [1 · Test safety](https://github.com/tnh4522/commerce-data-hub/pull/1) | Two-job [PR workflow](../.github/workflows/tests.yml), wrong-DB reset guard, untouched sentinel table. | Explicit CI module list; default `unittest discover` omits `check_reset_guard.py`. |
| [2 · Recovery](https://github.com/tnh4522/commerce-data-hub/pull/2) | [DB suite](../tests/test_integration_db.py) covers missing sources, bad batches, writer lock, rollback, recovery. | Simultaneous order + refund line change can hit FK rejection despite valid end state (B3). |
| [3 · KPI reconciliation](https://github.com/tnh4522/commerce-data-hub/pull/3) | [Fixture](KPI_DEFINITIONS.md) yields 48 − 6 = 42 USD, then 38 after late refund; catches date/channel drift, rounded rates, multi-line sums. | SQL checks miss duplicate keys on two marts; product labels unchecked (B4, B6). |
| [4 · Three BI pages](https://github.com/tnh4522/commerce-data-hub/pull/4) | [6 SQL & 14 cards](../dashboard/provision.py), independent event/paid date filters, channel filters 42 / 22 / 20 USD. | Cards query independently and can straddle a commit boundary, a known Section 6 design trade-off. |
| [5 · Portfolio](https://github.com/tnh4522/commerce-data-hub/pull/5) | [Case study & 47s video](CASE_STUDY_EN.md), screenshots, [benchmark conditions](BENCHMARK.md), pending rows, late refunds. | Video emphasizes KPIs and recovery; surface `new_raw=0` on rerun explicitly and separate cold startup when publishing. |
| [6 · Data contract](https://github.com/tnh4522/commerce-data-hub/pull/6) | A1–A4 covered by tests for timestamps, cursors, monotonic checkpoints, and [14 check names](../commerce_hub/quality.py). | Client checks only rows API actually emits; mock and client lack shared key normalization (B1, B8). |
| [7 · File & demo isolation](https://github.com/tnh4522/commerce-data-hub/pull/7) | A5 covered by [overwrite/recovery tests](../tests/test_dataset_files.py); [demo](../scripts/demo.ps1) isolates dirs, volumes, ports. | Running benchmark on a late-refund-modified directory aborts after initial load; validate seed before creating DBs. |
| [8 · Accepted history](https://github.com/tnh4522/commerce-data-hub/pull/8) | A6–A8 covered by [accepted history, item owners, invalid observations](ACCEPTED_HISTORY.md), idempotent upgrades, recovery tests. | [History check](../commerce_hub/history.py) runs during sync; snapshot check misses historical conflicts (B2); full history cannot be inferred from raw. |
| [9 · Freshness](https://github.com/tnh4522/commerce-data-hub/pull/9) | [Reconciliation](RECONCILIATION.md) separates checkpoint and snapshot; verifies 5 pending -> 5 published, >48h backfill, zero duplicates. | `passed=true` grades only inspected portions; schedulers need strict completion criteria (B7). |
| [10 · BI handoff](https://github.com/tnh4522/commerce-data-hub/pull/10) | [Metabase API test](../tests/metabase_demo.py) checks IDs, filters, −USD 6 (Oct 2), AOV USD 12 (Sep 30), blank AOV; run 4 failure preserves run 3, run 5 recovers across restart. | Operations card omits window start and source fetched counts; SQL check validation is weaker than pipeline (B5); restarts kept existing volumes. |

## 3. Reproduced Findings

Cases use targeted synthetic inputs; B4–B6 modify DB rows/views in test instances to verify drift detection (none observed spontaneously during demos).

### B1 · Reordering Two Same-Key Rows Publishes Different Revenue

Generated 501 copies of the first order in the [fixture](../fixtures/three_orders_orders.json) sharing one timestamp (`O0001…O0501`, distinct item IDs, header-only CSV), plus a second copy of `O0500` adjacent to the original with +50 cents unit price (qty 2) and +100 cents total so both rows are individually valid (502 rows, 501 IDs).

| Trial | Behavior on `main` |
|---|---|
| Page size 500, original first | Sync succeeds, 501 orders, 901,800 cents, SQL passes |
| Page size 500, higher-priced copy first | Sync succeeds, 501 orders, 901,900 cents, SQL passes |
| Page size 501, both copies on same page | Client catches duplicate ID in same-key probe |
| Post-publication full-file check | `FAIL / DRIFT` due to `O0500` conflict |

The [mock API](../commerce_hub/mock_api.py#L58) skips keys `<= cursor`. When a duplicate falls at the start of the next page, the [client](../commerce_hub/http_client.py#L118) sees only one copy, causing silent drift until a later check. Reject duplicates where snapshots are loaded.

### B2 · Acceptance Check Can Report `CURRENT` on a Batch `sync` Rejects

Loaded seed `20261213` with `upper=2026-12-14T00:00:00Z`, published `REF000001` at `2026-12-13T03:00:00Z` (7,600 cents), then re-inserted an older row at `2026-09-11T14:20:26Z` edited to 7,601 cents and regenerated the manifest. Latest rows and totals remain valid.

- `run_check(acceptance=True, record=True)` returned 8/8 `PASS`, recording `CURRENT` for run 2 and 86,270,000 cents.
- `sync` on the exact same source failed with `VERSION_CONFLICT` against run 1 while keeping run 2 safe. Reproduced on the 3-order fixture (600 -> 700 cents plus older row edited to 800 cents, net still 4,100 cents).
- [Reconciliation](../commerce_hub/reconciliation.py#L268) checked only each ID's latest version against staging, whereas [sync](../commerce_hub/pipeline.py#L356) validates full history before picking latest. Distinguish "current KPIs match" from "source file is replay-safe".

### Remaining Findings

| ID | Reproduction and result | Consequence |
|---|---|---|
| B3 | Load 3-order fixture; replace `ITM0000001` on `ORD000001` with `REPLACEMENT` and repoint `REF000001` to it with newer timestamps. Reference calc yields 4,200 cents, but [pipeline item deletion](../commerce_hub/pipeline.py#L445) runs before refund update, hitting `refunds_item_id_fkey` (`PUBLISH_ERROR`). | Rollback keeps run 1; retries stay blocked. Define line-move contract and publish order. |
| B4 | Add a zero-measure duplicate-key row to `mart.product_sales`. Standalone SQL passes while file check catches duplicate. [Check 14](../sql/003_quality_checks.sql#L176) covers only orders and `daily_sales`. | Duplicate SKU or cohort keys bypass SQL-only checks (reproduced on SKU; cohort inferred from SQL). |
| B5 | Rename saved `orders_have_items` check result while keeping 14 distinct passing rows; [Data Operations](../dashboard/05_data_operations_runs.sql#L10) still prints `14/14 passed`. | Pipeline validates names at runtime, yet corrupted/imported check rows display overly optimistic status. |
| B6 | Edit `product_name` of `ITM0000001` to `WRONG` in staging. Mart shows `WRONG` while snapshot check still reports `PASS/CURRENT`. [Reconciliation](../commerce_hub/reconciliation.py#L139) ignores names; [SKU query](../dashboard/04_product_sales_sku.sql#L17) takes lexicographic `MAX`. | Leaves totals intact, but multi-name SKUs need an explicit convention rather than `MAX`. |
| B7 | Keep `orders.json`, delete `refunds.csv`. `check --json --record` exits 0 with `passed=true`, `scope=incomplete`, `snapshot=UNKNOWN`. | Matches [current contract](RECONCILIATION.md), yet schedulers relying solely on exit code treat incomplete checks as green. |
| B8 | Mock treats naive timestamps as UTC while client rejects with `EXTRACT_ERROR`; CSV `--5` passes [string check](../commerce_hub/core.py#L146) before raising `NORMALIZE_ERROR`. | Both block publication, yet need consistent rules and precise ID/field diagnostics for operators. |

## 4. Implementation Roadmap

Milestones 6–10 originally reserved numbers 11–13 for conditional extensions. To keep "implement the next milestone" immediately actionable on the repo, milestones 11–15 are renumbered around these post-merge findings while retaining the three conditional directions in Section 5.

P0 precedes external data use; P1 precedes scheduled handoff. Effort estimates cover code, tests, and docs for a familiar engineer (excluding partner/review/access wait times).

| Milestone | Priority | Effort | Dependencies | Exit criterion |
|---|---|---:|---|---|
| 11 · Snapshot & pagination integrity | P0 | 7–10h | `main` after #10 | B1 blocked pre-publication; B8 reports accurate context |
| 12 · History verification & strict check | P0 | 11–16h | Milestone 11 | B2 caught prior to certification; B7 has strict exit mode |
| 13 · Atomic order & refund line updates | P1 | 6–9h | Milestones 11–12 | B3 publishes atomically or rejects cleanly per contract |
| 14 · SQL quality & dashboard evidence | P1 | 9–13h | Milestone 12 | B4–B6 covered by DB and Metabase tests |
| 15 · Repeatable handoff & recovery drill | P1 | 8–12h | Milestones 13–14 | Clean-restore standalone stack with verified reports |
| **Total** | | **41–60h** | | **~4–5 weeks at 12 hours/week** |

### Milestone 11 · Prevent Conflicts Before Pagination

1. **Reproduce, 2–3 hours.** Extend [HTTP tests](../tests/test_http_client.py) and [DB tests](../tests/test_integration_db.py) using B1 across page sizes 1, 2, 499, 500, 501, reversed order, whitespace-padded IDs, equivalent timezone representations, and multiple valid IDs sharing one timestamp, establishing a good checkpoint beforehand.
2. **Implement, 3–4 hours.** Normalize keys before indexing `OrdersSnapshotStore` using client rules; enforce one current row per ID in snapshots before serving any page, distinguishing structural errors, duplicate IDs, and same-version hash conflicts (log code and ID, not full payloads). Keep client validation for external APIs. Validate integer strings prior to casting into `ValidationError`.
3. **Verify, 2–3 hours.** Valid sources yield 501/501 IDs once at all page sizes; B1 never publishes 901,800 or 901,900 cents and leaves staging, history, and checkpoints untouched. Distinguish pre-startup snapshot failures from in-run errors; fix snapshot, restart mock, and rerun once. External APIs still require independent row counts or snapshot proofs to detect omitted rows.

**Rollback.** Revert image and keep bad snapshots quarantined; never run prior code against duplicate-key snapshots.

### Milestone 12 · Unify History Proof and Check Semantics

1. **History checks, 4–6 hours.** Extract batch lookup in [history.py](../commerce_hub/history.py) so both `sync` and `check` verify source type, ID, UTC timestamp, hash, and item ownership across all eligible versions before selecting latest. Only published rows reserve slots; handle legacy unverified data separately; never widen `hub_reader` to raw tables; report `UNKNOWN` rather than `PASS` when privileges are insufficient.
2. **Machine-readable output, 3–4 hours.** Add `history_status` and conflict details (`id`, `updated_at`, `published_run_id`) while keeping checkpoint KPI status separate. Block `CURRENT` and fail acceptance/recording when history conflicts. Add `--require-current` for strict schedulers (mutually exclusive with `--changes` and `--sql-only`) while preserving default behavior for pending rows; store in existing `coverage` JSON without unnecessary migrations.
3. **Tests and cutover, 4–6 hours.** Verify B2 on both fixture and 10k datasets covering matching replays, previously rejected revisions, legacy item owners, delta runs, missing files, shared cutoffs across runs, and audit recording errors. Replace string parsing in [benchmark.py](../scripts/benchmark.py) with JSON plus compatibility tests, verify default checks stay read-only, and compare query count/latency vs Milestone 10.

| Acceptance case | Required outcome |
|---|---|
| Complete sources, no pending rows or conflicts | Both default and strict modes pass |
| 5 refunds at `== upper` | Default passes checkpoint with `PENDING` snapshot; strict exits non-zero until next cutoff |
| Delta-only or missing file | Checked portion reports status; whole source not certified |
| Older row edited (bad hash), latest row valid | Identifies conflicting ID and run; acceptance fails with published data unchanged |

**Rollback.** Keep legacy JSON fields during transition; if reverting the runner, drop new flags and retain separate raw/published/manifest checks.

### Milestone 13 · Safe Publication Order for Order Line Moves

1. **Contract, 1–2 hours.** Allow updating a refund's `item_id` to a new line on the **same** order when both order and refund revisions are newer, final totals are valid, and old item ownership remains intact. Reject cross-order moves explicitly; never infer refund deletions from missing CSV rows.
2. **Transaction order, 3–4 hours.** After batch validation, upsert orders and new items, update refunds, then prune deleted items for updated orders only—keeping FK constraints and SQL checks inside one transaction. Do not relax DB constraints to work around ordering errors.
3. **Tests, 2–3 hours.** Verify B3 preserves 4,200 cents, one refund, and prior item ownership; cover pending moves, cross-order moves, over-refunds, same-timestamp pairs, post-update SQL failures, rollback verification across all tables, and `new_raw=0` on rerun.

**Rollback.** Keep source files and prior state; hold line-move batches if reverting to earlier code without erasing history evidence.

### Milestone 14 · SQL Quality and Dashboard Evidence

1. **Report keys, 3–4 hours.** Expand `no_duplicate_keys` to cover cohorts `(paid_date_vn, channel, currency)` and product sales `(paid_date_vn, channel, currency, sku)` while retaining 14 check names. Verify via zero-value duplicate test views that both `check --sql-only` and publication checks catch duplicates.
2. **Check evidence, 3–4 hours.** Align Data Operations with Python's versioned check-name registry; test 0/13/14, renamed, duplicated, failing, and missing-evidence runs. Surface `window_lower`, `orders_fetched`, and `refunds_fetched` alongside published counts while separating sync-time pending from check-time pending.
3. **Product labels & BI, 3–5 hours.** Reconcile SKU product names across sources, staging, and marts on fixed catalogs (and require an explicit sale-time vs current-name choice before supporting renames). Run the Metabase API test on an empty app DB, provision twice, test all 3 channels and empty dates, restart services, verify all 14 cards, and ensure screenshots don't hide pending rows.

**Rollback.** Back up custom dashboards before provisioning; re-apply verified SQL and managed card definitions without deleting historical audit evidence.

### Milestone 15 · Repeatable Handoff, Recovery, and Re-Benchmark

1. **Packaging, 2–3 hours.** Ensure CI discovers new test modules including the reset guard; test from a clean checkout; record exact dependency/image versions; audit `.dockerignore` and log hygiene; tie on-demand Metabase evidence to commit SHA while keeping PR jobs lightweight.
2. **Backup and restore drill, 4–6 hours.** Pause writes at a known checkpoint, dump both `commerce` and `metabaseappdb` plus matching sources, restore into an isolated project with required roles, verify checkpoints, history, item owners, cent totals, and API queries prior to reprovisioning, test rejecting a corrupted dump, and measure backup/restore timings so owners can pick RTO/RPO targets.
3. **Evidence, 2–3 hours.** Validate seed, 10k orders, 903 refunds, and snapshot hashes before creating benchmark DBs; time service startup and 3 × 3 syncs; capture CSVs, SHA, cache state, median, and range; include `new_raw=0` evidence in demo deliverables before considering any performance optimization.

**Acceptance and rollback.** Independent restore matches checkpoint, cents, and dashboard IDs before allowing writes. On failure, discard the test restore target, keep primary intact, investigate, and retry without cutting over production connections.

## 5. Usage-Driven Extensions

| Prior plan direction | Trigger to start | Scope and decision gate |
|---|---|---|
| Prior 11 · Real store connector | Pilot store, read access, verified export; B1–B3 resolved or compatible upstream contract | One store, timezone, USD; map IDs, statuses, cancellations, refunds, deletions, cursors in isolated DB; test mid-page drift, disconnects, backfills; zero PII in logs/demos |
| Prior 12 · Scheduled sync & alerts | Assigned owner, SLA, recipient channel, RTO/RPO; distinguish failure vs pending vs incomplete evidence | Single-writer `sync -> check` chain; test delays, source outage, DB loss, duplicate suppression, recovery before enabling real alerts |
| Prior 13 · Closed-period reports | Need historical period reproducibility or cross-card consistency | Filter cards by shared `published_run_id`; test viewing 86,270,000 vs 86,250,150 side-by-side during live syncs; measure storage and set retention |

Keep scope to one store until multi-store identity is specified; defer dbt, new warehouse engines, and forecasting while current gaps remain solvable in Python and PostgreSQL.

## 6. Per-PR Completion Standards

- Branch from latest `main` with pre-fix reproducers, post-fix verification, and rollback steps. Test migrations on both fresh DBs and legacy copies across two runs, rollback, and total checks.
- Keep both CI jobs green on the final SHA against the 22 unit + 27 integration baseline; never test against live operational databases.
- Monetary changes require 3-order fixture and 10k acceptance checks; BI changes require API verification; track cent diffs, counts, and check evidence separately.
- Never treat `sync` success, `passed=true`, or zero mart diff alone as full certification; always report published run ID, cutoff, source scope, audit status, and reproduction conditions together.
