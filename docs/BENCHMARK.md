# Sync benchmark on PostgreSQL 17

On 14 December 2026, the median time for an unchanged sync fell from **13.273 s to 2.830 s** including Docker Compose. The same 903 refund rows were read in both versions. Neither rerun wrote a new version or changed net sales.

## Milestone 10 verification

On 14 December 2026, the [same runner](../scripts/benchmark.py) completed nine checks on [97cfc12](https://github.com/tnh4522/commerce-data-hub/commit/97cfc124b68c35a46584d92647379dc862f6cbf1). The input had 10,000 orders and 903 initial refunds. The first attempt stopped at the input count check because the rehearsal copy already contained five late refunds. The [recorded trials](benchmarks/m10.csv) used a freshly generated export with the same order file hash and a new database per trial.

| Step | Pipeline seconds, median (range) | Compose seconds, median (range) | Net sales (USD) |
|---|---:|---:|---:|
| Full load | 10.950 (10.871–11.004) | 13.095 (13.052–13.185) | 862,700.00 |
| Unchanged | 0.765 (0.739–0.880) | 3.055 (2.949–3.200) | 862,700.00 |
| Five late refunds | 0.933 (0.765–1.361) | 3.218 (2.909–4.758) | 862,501.50 |

The measurements cover sync only. The [restart and dashboard checks](METABASE_HANDOFF.md) ran separately. These three samples per step describe the local workload. The earlier comparison below used different commits.

## Measurements

Each cell reports the median in seconds followed by the minimum and maximum across three trials. The baseline was [8e2bf7d](https://github.com/tnh4522/commerce-data-hub/commit/8e2bf7dbc65922a01c022fb978501e1cc003afd1). The demo and second series used [b47d2da](https://github.com/tnh4522/commerce-data-hub/commit/b47d2da08d1c962e102b66bcdef639d46e645b4b). Download the individual observations for the [baseline](demo/baseline.csv) and [demo](demo/measurements.csv).

| Step | Pipeline before | Pipeline after | Compose before | Compose after |
|---|---:|---:|---:|---:|
| Full load | 21.097 (20.193–23.257) | 11.184 (10.909–11.838) | 22.965 (22.232–25.491) | 13.223 (12.977–14.052) |
| Unchanged | 11.134 (11.061–12.857) | 0.721 (0.708–0.744) | 13.273 (13.133–14.895) | 2.830 (2.664–2.833) |
| Five late refunds | 0.831 (0.813–1.199) | 0.781 (0.743–0.843) | 2.930 (2.684–3.875) | 2.791 (2.699–2.801) |

All 18 syncs passed `check --acceptance`. The table below applies to every trial in both series. Published counts are rows written to staging in that step. The second and third steps read the entire CSV. No order fell within the API's 48-hour lookback on the test date.

| Step | Orders fetched | Refunds read | New raw | Orders published | Refunds published | Net sales (USD) |
|---|---:|---:|---:|---:|---:|---:|
| Full load | 10,000 | 903 | 10,903 | 10,000 | 903 | 862,700.00 |
| Unchanged | 0 | 903 | 0 | 0 | 0 | 862,700.00 |
| Five late refunds | 0 | 908 | 5 | 0 | 5 | 862,501.50 |

## Why the first rerun took longer

A separate diagnostic on the baseline timed the CSV reader (0.010 s), raw writes (0.239 s), staging read (0.282 s) and the SQL quality checks, including mart reconciliation (14.584 s of 15.246 s). PostgreSQL had yet to analyze the three staging tables. After a manual `ANALYZE`, the same checks took 0.406 s on an unchanged sync. These diagnostic runs are excluded from the table.

The [pipeline](../commerce_hub/pipeline.py) now runs `ANALYZE stg.orders, stg.order_items, stg.refunds` inside a full load that writes orders, immediately before the 14 checks. This gives the planner statistics on the newly inserted data before commit. Incremental runs skip the extra statement. The smaller difference for late refunds falls within the observed variation. Three samples per step describe this local workload only.

## Test conditions

- Windows 11 Home Insider Preview, Intel Core i5-10300H at 2.50 GHz, 8 logical processors, 16 GB RAM. Docker Desktop had 8 CPUs and about 7.67 GiB RAM available.
- Docker Engine 29.6.2, Compose 5.3.1, PostgreSQL 17.12, Python 3.12.14 on the host and 3.12.16 in the container, psycopg 3.3.10. Metabase v0.65.9.4 was started separately for the walkthrough.
- Images were built and services healthy before timing. Each series used a dedicated Compose project and fresh PostgreSQL volume. Each trial started in a new database on that running server with a fresh copy of the seed files. OS and database caches were left warm between steps. The mock API served one immutable orders snapshot. The benchmark services used the internal Docker network.
- The inner timer wraps `run_sync` in the container. The outer timer wraps the entire `docker compose run --rm -T ...` call, including startup, imports, processing and teardown. Both use `time.perf_counter()`. Building, generating data, waiting for the late-refund cutoff, creating databases and running acceptance checks are outside both timers.

## Reproduce the experiment

Use a new checkout in a fresh PowerShell session on Windows with Docker Compose, Python 3.12 and the repository defaults. Keep existing project data and database settings separate. The script expects the September–November 2026 snapshot to be entirely outside the 48-hour lookback. Use synchronized host and Docker clocks.

```powershell
$env:COMPOSE_PROJECT_NAME = 'hubbench' + [guid]::NewGuid().ToString('N')
$env:COMPOSE_FILE = 'docker-compose.yml;scripts/benchmark.compose.yml'
python -m commerce_hub generate --data-dir data --orders 10000 --seed 20261213
docker compose build pipeline mock-api
docker compose up -d --wait postgres mock-api
python scripts/benchmark.py
```

The [runner](../scripts/benchmark.py) creates three uniquely named databases as `hub_admin` and mounts a temporary source copy for each trial. It appends five refunds with seed `9999` and waits two seconds because the publication cutoff is exclusive. It checks row counts and compares the published net with the **whole** manifest in addition to the cutoff-aware acceptance checks. A refund recorded in raw at the exact cutoff could otherwise pass reconciliation while awaiting publication.

Expect nine rows in `measurements.csv` plus a header. Save that file before repeating. To measure the baseline, copy the same runner and [Compose override](../scripts/benchmark.compose.yml) into a clean checkout of `8e2bf7d` and repeat with a new project name.

When finished, confirm `docker compose ps` lists only this disposable project. Run `docker compose down --volumes` in that same session to discard its databases, then close the session.
