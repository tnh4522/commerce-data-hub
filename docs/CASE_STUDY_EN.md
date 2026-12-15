# How five late refunds changed the sales report

[Watch the 53-second milestone 20 demo (MP4)](demo/commerce-data-hub.mp4) · [Reproduce the walkthrough](../README.md) · [Inspect the benchmark](BENCHMARK.md)

A retailer sells through its website and a marketplace. The orders API and the refund export arrive on different schedules. When a refund appears days after payment, finance needs to know **when the money went back**, while merchandising needs to know **what the original orders earned**.

I tested both questions on 10,000 synthetic orders with the [automated walkthrough](../scripts/demo.ps1). Five late refunds reduced net sales by **USD 198.50**. Just three additional orders joined the set of refunded orders. The number of paid orders stayed at 8,509.

The first six seconds show the rerun measured on [9d8a561](https://github.com/tnh4522/commerce-data-hub/commit/9d8a5618a7dfa39098aef2953421ab1b989731d2). Run 2 read 903 refunds, wrote no staging rows and returned `new_raw=0`. The remaining footage and screenshots show the earlier dashboard walkthrough. The [API rehearsal](RECOVERY.md) checks the saved cards on the new build.

## From initial load to recovery

The walkthrough starts with an empty database and uses the default dashboard dates of September 1 through November 30, 2026, across both channels. Monetary values are in USD.

| Sync | New raw versions | Refunds published in this sync | Refunded orders to date | Refunds to date | Net sales | Published run |
|---|---:|---:|---:|---:|---:|---:|
| 1 · Full load | 10,903 | 903 | 726 | 31,281.00 | 862,700.00 | 1 |
| 2 · Same input | 0 | 0 | 726 | 31,281.00 | 862,700.00 | 2 |
| 3 · Late refunds | 5 | 5 | 729 | 31,479.50 | 862,501.50 | 3 |
| 4 · Invalid refund | 1 | 0 | 729 | 31,479.50 | 862,501.50 | 3 |
| 5 · Valid CSV restored | 0 | 0 | 729 | 31,479.50 | 862,501.50 | 5 |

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

Run 4 read [a deliberately invalid CSV](../scenarios/over_refund.csv). With seed `20261213`, order `ORD000001` was pending. Validation rejected its refund before the amount check. The rejected version remained in raw history and one diagnostic appeared in quarantine. The dashboard labels the SQL checks for run 4 **Not run**. The published data from run 3 passed all 14 checks.

The screenshot shows the checkpoint for run 3 at **22:29:39 UTC+7**. Publication finished one second later. A separate `check --acceptance --record` at 22:29:49 verified the same cutoff against the original files. The three reports matched staging to the cent.

![Data Operations with run 4 failed, run 3 published, one quarantined row and zero reconciliation differences](demo/data-operations.png)

Run 5 used the original verified export again. It published no duplicate rows, recorded no new raw versions and moved the checkpoint forward. After a service restart, the [Metabase API test](../tests/metabase_demo.py) queried the existing dashboard without provisioning it again. The dashboard, three tabs and 14 cards retained their IDs. Net sales remained USD 862,501.50.

![Data Operations after recovery, showing run 5 published and the failed run in history](demo/recovered.png)

## How the pipeline protects these numbers

- **Ingest.** The [orders client](../commerce_hub/http_client.py) pages by update time and order ID with a 48-hour lookback on incremental syncs. The refund file is read in full. A version key includes the source, ID, update time and payload hash. The unchanged run read all 903 refunds and recorded `new_raw=0`.
- **Publish.** A [single writer](../commerce_hub/pipeline.py) records raw versions before validating the merged state. Staging changes, [14 SQL checks](../sql/003_quality_checks.sql) and checkpoint advancement share a transaction. Only versions earlier than the cutoff are eligible.
- **Report.** Order lines and refunds are aggregated separately before joining. This keeps multiple refunds from multiplying line revenue. The [reference calculation](../commerce_hub/core.py) independently checks amounts in integer cents by date, channel, currency and SKU. See the [KPI definitions](KPI_DEFINITIONS.md) for a three-order example.

## What the dashboard can read

On the old schema, a test login could read customer IDs, quarantined payloads and newly created tables. We reproduced those permissions with synthetic records. The dashboard now reads [five aggregate views](../sql/007_dashboard_access.sql). It shows the failure code and the published run without exposing the underlying order or the error message. Operators can verify individual versions through a separate read-only role. Only the pipeline records the audit.

## What changed after profiling

In [milestone 20](BENCHMARK.md#milestone-20-verification), an unchanged sync took a median **0.969 seconds** inside the container. Checking the full source and its publication history took another **2.234 seconds**. Including Compose, the two separate commands took 3.284 and 4.494 seconds respectively. A scheduler needs to allow time for both.

The [milestone 10 rerun](BENCHMARK.md#milestone-10-verification) took a median of 0.765 seconds inside the pipeline and 3.055 seconds including Compose. In the earlier performance benchmark, the median unchanged sync fell from **13.273 s to 2.830 s** including Compose startup. The initial load now refreshes PostgreSQL statistics before the mart checks. The [benchmark](BENCHMARK.md) includes per-trial timings, input and publication counts, hardware and replication steps.

This exercise uses a mock API and generated refunds. Reports reflect the latest known refunds, so a prior paid cohort can change. Reproducing a previously closed reporting period would require snapshots by publication.
