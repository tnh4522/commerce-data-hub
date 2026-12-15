# Sync benchmark on PostgreSQL 17

## Milestone 20 verification

On 15 December 2026, [9d8a561](https://github.com/tnh4522/commerce-data-hub/commit/9d8a5618a7dfa39098aef2953421ab1b989731d2) passed [nine syncs and nine strict checks](benchmarks/m20.csv). All three unchanged runs read 903 refunds, produced `new_raw=0` and kept USD 862,700.00 in net sales. Five additional refunds brought each trial to USD 862,501.50.

| Step | Sync (s) | Sync with Compose (s) | Check (s) | Check with Compose (s) |
|---|---:|---:|---:|---:|
| Full load | 9.763 (9.549–9.874) | 11.952 (11.780–12.106) | 2.219 (2.123–2.374) | 4.561 (4.510–4.838) |
| Unchanged | 0.969 (0.918–0.978) | 3.284 (3.167–3.658) | 2.234 (2.072–2.328) | 4.494 (4.381–4.566) |
| Five late refunds | 0.945 (0.941–1.386) | 3.115 (3.080–3.807) | 2.155 (2.055–2.170) | 4.356 (4.314–4.600) |

Each cell shows the median and observed range over three fresh databases. The [runner](../scripts/benchmark.py) timed `run_sync` and the CLI call `check --acceptance --require-current --json` separately inside the containers. Each outer timer includes the corresponding Compose invocation. The full snapshot check took longer than either incremental sync inside the container. These measurements do not isolate individual SQL queries, and no performance tuning was applied.

[Service measurements](benchmarks/m20-services.csv) cover one observation each. PostgreSQL and the mock API started in 6.382 s with images built and a new volume. The separate [Metabase rehearsal](RECOVERY.md) took 2.072 s to back up and 76.068 s to restore and verify. The rehearsal and test suites finished before the benchmark. The isolated test database was idle. OS and Docker caches were left warm. The same mock API served all trials, each with a private copy of the verified seed.

The Windows host used Python 3.14.5, Docker Engine 29.6.2 and Compose 5.3.1 with 8 CPUs and 7.67 GiB of Docker memory. The pipeline used Python 3.12.16 and psycopg 3.3.10. The Python, PostgreSQL 17.12 and Metabase v0.65.9.4 image digests matched the milestone 15 table below.

## Milestone 15 verification

On 15 December 2026, a clean checkout of [4de155a](https://github.com/tnh4522/commerce-data-hub/commit/4de155aa799ba56bb0e06e191a0e22238ae762b9) completed [nine measurements](benchmarks/m15.csv). **Every second sync read 903 refunds and returned `new_raw=0`** with no writes to staging and unchanged net sales. All nine acceptance checks required a current snapshot. Five late refunds reduced net sales by USD 198.50 in each trial.

Startup took **6.269 seconds** from invoking `docker compose up -d --wait postgres mock-api` until both services were healthy. This was one observation with images already built, a new project and an empty PostgreSQL volume. The following times exclude that startup.

| Step | Pipeline seconds, median (range) | Compose seconds, median (range) | New raw | Net sales (USD) |
|---|---:|---:|---:|---:|
| Full load | 11.028 (10.366–11.943) | 13.475 (13.396–14.801) | 10,903 | 862,700.00 |
| Unchanged | 1.062 (1.030–1.183) | 3.769 (3.366–3.997) | 0 | 862,700.00 |
| Five late refunds | 0.962 (0.905–1.423) | 3.455 (3.061–4.041) | 5 | 862,501.50 |

Each trial used a new database, a fresh private copy of the same verified export and the same running mock API. OS and server caches were left warm. Both sync timers exclude input validation, database creation, late-refund generation and acceptance checks. The [Metabase recovery exercise](RECOVERY.md) and local test suites had finished before timing. Other existing Docker services were left running. These three samples per step describe local variation. No query or pipeline tuning was applied.

The Windows host ran Python 3.14.5, Docker Engine 29.6.2 and Compose 5.3.1 with 8 CPUs and 7.67 GiB of Docker memory. The pipeline image used CPython 3.12.16, psycopg and psycopg-binary 3.3.10, and typing_extensions 4.16.0. The image references below record what the local runs used. Recheck them when reproducing the experiment because Python and PostgreSQL tags can move.

| Image | Resolved digest |
|---|---|
| `python:3.12-slim` | `sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` |
| `postgres:17` (17.12) | `sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9` |
| `metabase/metabase:v0.65.9.4` (recovery only) | `sha256:01a2ae58116243d53aec7989cc51f8d650582ea4c8a9104320f9e3ad2201a031` |

## Earlier results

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

Use a new checkout in a fresh PowerShell session on Windows with Docker Compose, Python 3.12 or 3.14 on the host and the repository defaults. The pipeline runs on Python 3.12 inside Docker. Keep existing project data and database settings separate. The script expects the September–November 2026 snapshot to be entirely outside the 48-hour lookback. Use synchronized host and Docker clocks.

```powershell
$env:COMPOSE_PROJECT_NAME = 'hubbench' + [guid]::NewGuid().ToString('N')
$env:COMPOSE_FILE = 'docker-compose.yml;scripts/benchmark.compose.yml'
git rev-parse HEAD
git status --porcelain
python -m commerce_hub generate --data-dir data --orders 10000 --seed 20261213
if ($LASTEXITCODE) { throw 'Generation failed' }
python -c "from scripts.benchmark import verify_seed; from pathlib import Path; verify_seed(Path('data'))"
if ($LASTEXITCODE) { throw 'Invalid source' }
docker compose build pipeline mock-api
if ($LASTEXITCODE) { throw 'Build failed' }
$timer = [Diagnostics.Stopwatch]::StartNew()
docker compose up -d --wait postgres mock-api
$timer.Stop()
if ($LASTEXITCODE) { throw 'Startup failed' }
$timer.Elapsed.TotalSeconds
python scripts/benchmark.py
```

Before opening the CSV and again on each private copy before `createdb`, the [runner](../scripts/benchmark.py) checks seed 20261213, 10,000 orders, 903 refunds and 86,270,000 net cents. It verifies the two SHA-256 values below after converting CRLF to LF. The manifest timestamp varies on every export. A late-refund append removes the original seed marker. Regenerate old exports in an empty directory.

| Seed file | SHA-256 |
|---|---|
| `orders.json` | `328350f31643548a6a522063a245176d5341dbc3fd34a1c4418925bad2d8f08a` |
| `refunds.csv` | `4b69cb4848721db13746d4caa1f3e8e1077f4ef19ef68646e7625414dfdf1aa1` |

The runner creates three uniquely named databases as `hub_admin` and mounts a temporary source copy for each trial. It appends five refunds with seed `9999` and waits two seconds because the publication cutoff is exclusive. The runner now calls `check --acceptance --require-current --json`, reads `db_totals`, checks row counts and compares the published net with the **whole** manifest. Pending rows stop the benchmark even when the checkpoint totals match.

Expect nine rows in `measurements.csv` plus a header. Save that file before repeating. To reproduce the original baseline, copy the [historical runner](https://github.com/tnh4522/commerce-data-hub/blob/f89a6eb4aaab6cc5783842eb1207d9ea942b6f82/scripts/benchmark.py) and [Compose override](../scripts/benchmark.compose.yml) into a clean checkout of `8e2bf7d`. That revision predates the seed marker and JSON checks.

When finished, confirm `docker compose ps` lists only this disposable project. Run `docker compose down --volumes` in that same session to discard its databases, then close the session.
