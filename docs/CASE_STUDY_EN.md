# Commerce Data Hub & Sales Dashboard — Case Study

## Problem Statement

An e-commerce store receives order data from a paginated REST API (`web` and `marketplace` channels) and refund records from a CSV export that frequently includes late-arriving updates. Management needed:
1. Accurate net sales reporting without double-counting when orders have multiple line items and multiple refunds.
2. Clear separation between **event-day cashflow** (sales on payment date minus refunds on refund date) and **paid-order cohort performance** (attributing late refunds back to the original order's payment date).
3. Correct local reporting in `Asia/Ho_Chi_Minh` (UTC+7) for orders near UTC midnight.
4. Safe, idempotent ingestion with data-quality gates that prevent bad batches (over-refunds, orphan refunds, version conflicts) from corrupting published dashboards.

## Architecture

- **Extraction (`commerce_hub/http_client.py`, `commerce_hub/mock_api.py`)**: Keyset-paginated (`(updated_at, order_id)`) API client with finite exponential-backoff retries (max 4 retries on 429/5xx/network errors, respecting `Retry-After`), fail-fast on 4xx contract errors, and duplicate-cursor loop detection.
- **Raw Version History (`raw.records`)**: Append-only JSONB version log keyed by `(source_type, source_id, source_updated_at, payload_hash)`. Existing versions are never re-tagged on reruns.
- **Validation & Normalization (`commerce_hub/core.py`)**: Enforces integer cents, UTC timestamps, header-to-line-item totals, referential integrity, and same-timestamp version conflict detection before publishing.
- **Atomic Publish (`commerce_hub/pipeline.py`)**: Uses PostgreSQL advisory locks, a 48-hour incremental lookback window, single-transaction upserts to `stg.orders`, `stg.order_items`, and `stg.refunds`, followed by 14 SQL quality checks (`sql/003_quality_checks.sql`) and checkpoint advancement. Failures roll back staging/checkpoint while preserving quarantine diagnostics in `ops.quarantine`.
- **Reporting Marts (`sql/002_marts.sql`) & Metabase (`dashboard/`)**: Pre-aggregated grain-safe views (`mart.order_metrics`, `mart.daily_sales`, `mart.daily_order_cohorts`, `mart.product_sales`) and 6 parameterized SQL questions.

## Verification & Measured Benchmarks

All checks were executed locally using Docker Compose (`postgres:17`, Python 3.12, 10,000 synthetic orders + 903 refund rows, warm local SSD):

- **Unit & Integration Tests**: 12 unit tests + full `commerce_test` PostgreSQL integration suite (3-order hand-check fixture, idempotency, late-refund update, over-refund rollback/quarantine, version conflict).
- **14 SQL Quality Checks & Reconciliation**: Verified against `manifest.json` and independent Python reference calculations.
- **Measured Run Timings** (Windows host, Docker Desktop, `postgres:17`, Python 3.12 container, 10,000 orders + 903/908 refund rows, includes `docker compose run --rm` container startup overhead):
  - Cold full sync (`--full`, 10,000 orders + 903 refunds, `new_raw=10903`): **38.12s**
  - Idempotent incremental rerun (0 orders fetched, 903 refunds scanned, `new_raw=0`): **18.56s**
  - Incremental late-refund sync (5 new refunds appended, `new_raw=5`, `published=5`): **4.38s**
