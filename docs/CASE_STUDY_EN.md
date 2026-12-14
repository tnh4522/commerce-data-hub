# How five late refunds changed the sales report

[Watch the 47-second demo (MP4)](demo/commerce-data-hub.mp4) · [Reproduce the walkthrough](../README.md) · [Inspect the benchmark](BENCHMARK.md)

A retailer sells through its website and a marketplace. The orders API and the refund export arrive on different schedules. When a refund appears days after payment, finance needs to know **when the money went back**, while merchandising needs to know **what the original orders earned**.

I tested both questions on 10,000 synthetic orders using [commit b47d2da](https://github.com/tnh4522/commerce-data-hub/commit/b47d2da08d1c962e102b66bcdef639d46e645b4b). Five late refunds reduced net sales by **USD 198.50**. Just three additional orders joined the set of refunded orders. The number of paid orders stayed at 8,509.

## From load to rollback

The walkthrough starts with an empty database and uses the default dashboard dates of September 1 through November 30, 2026, across both channels. Monetary values are in USD.

| Sync | New raw versions | Refunds published in this sync | Refunded orders to date | Refunds to date | Net sales | Published run |
|---|---:|---:|---:|---:|---:|---:|
| 1 · Full load | 10,903 | 903 | 726 | 31,281.00 | 862,700.00 | 1 |
| 2 · Same input | 0 | 0 | 726 | 31,281.00 | 862,700.00 | 2 |
| 3 · Late refunds | 5 | 5 | 729 | 31,479.50 | 862,501.50 | 3 |
| 4 · Invalid refund | 1 | 0 | 729 | 31,479.50 | 862,501.50 | 3 |

### Sales Overview

The [event-day view](../sql/002_marts.sql) records merchandise on the payment date and successful refunds on the refund date, using Vietnam local time. After run 3, USD 893,981.00 in merchandise less USD 31,479.50 in refunds leaves USD 862,501.50 in net sales. Shipping and tax are excluded.

![Sales Overview after five late refunds, showing 8,509 paid orders and net sales of USD 862,501.50](demo/sales-overview.png)

### Orders & Products

Consider the USD 95 refund `REF000907` for web order `ORD006569`. Its payment date was September 28 and its refund date was October 3. Both reports reflect the same refund once.

| Question for the web channel | Before run 3 | After run 3 |
|---|---:|---:|
| What were net sales on October 3? | 10,446.00 | 10,351.00 |
| How much did orders paid on September 28 earn after refunds? | 8,414.00 | 8,319.00 |

Across all paid orders, the post-refund average order value is USD 862,501.50 divided by 8,509, or **USD 101.36**. The [cohort query](../dashboard/03_cohort_kpis.sql) uses the original paid date. The product report counts units sold because a refund amount alone cannot tell us how many units were returned.

![Orders and Products showing AOV before and after refunds, the refunded-order rate and sales by SKU](demo/orders-products.png)

### Data Operations

Run 4 read [a deliberately invalid CSV](../scenarios/over_refund.csv). With seed `20261213`, order `ORD000001` was pending. Validation rejected its refund before the amount check. The rejected version remained in raw history and one diagnostic appeared in quarantine. The dashboard shows zero checks for run 4 because validation stopped the run before the SQL checks began.

Both before and after the failure, `ops.checkpoints` pointed to **run 3** with the same exclusive cutoff of **2026-12-14 10:35:04 UTC**. Running `check --acceptance` again against the original source files passed all 14 SQL checks and reconciled the three reports. The checkpoint identifies the publication that readers can rely on.

![Data Operations with run 4 failed, run 3 published, one quarantined row and zero reconciliation differences](demo/data-operations.png)

## How the pipeline protects these numbers

- **Ingest.** The [orders client](../commerce_hub/http_client.py) pages by update time and order ID with a 48-hour lookback on incremental syncs. The refund file is read in full. A version key includes the source, ID, update time and payload hash. The unchanged run read all 903 refunds and recorded `new_raw=0`.
- **Publish.** A [single writer](../commerce_hub/pipeline.py) records raw versions before validating the merged state. Staging changes, [14 SQL checks](../sql/003_quality_checks.sql) and checkpoint advancement share a transaction. Only versions earlier than the cutoff are eligible.
- **Report.** Order lines and refunds are aggregated separately before joining. This keeps multiple refunds from multiplying line revenue. The [reference calculation](../commerce_hub/core.py) independently checks amounts in integer cents by date, channel, currency and SKU. See the [KPI definitions](KPI_DEFINITIONS.md) for a three-order example.

## What changed after profiling

On this machine, the median unchanged sync fell from **13.273 s to 2.830 s** including Compose startup. The initial load now refreshes PostgreSQL statistics before the mart checks. The [benchmark](BENCHMARK.md) includes per-trial timings, input and publication counts, hardware and replication steps.

This exercise uses a mock API and generated refunds. Reports reflect the latest known refunds, so a prior paid cohort can change. Reproducing a previously closed reporting period would require snapshots by publication.
