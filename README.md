# Commerce Data Hub & Sales Dashboard

Pipeline dữ liệu tích hợp (Orders API + Refunds CSV -> PostgreSQL 17 -> Metabase) với cơ chế lưu lịch sử phiên bản thô (`raw`), chuẩn hóa/kiểm định hợp đồng dữ liệu, công bố nguyên tử (`stg`), 14 SQL quality checks (`ops`), và các lớp báo cáo tách biệt **Event-Day** và **Paid-Order Cohort** (`mart`).

## Cấu trúc mã nguồn

1. `commerce_hub/generate.py`: Sinh dữ liệu synthetic (10.000 đơn hàng, kênh `web`/`marketplace`, `USD`), `refunds.csv`, `manifest.json` và tiện ích thêm late refund.
2. `commerce_hub/core.py`: Hợp đồng dữ liệu, chuẩn hóa UTC/cents, kiểm tra xung đột phiên bản và bộ tính toán đối soát độc lập bằng Python.
3. `commerce_hub/mock_api.py` & `commerce_hub/http_client.py`: Mock Orders API (chuẩn hóa snapshot bất biến, phân trang keyset `(updated_at, order_id)`) và HTTP client có retry hữu hạn (tối đa 4 lần với exponential backoff + jitter, tôn trọng `Retry-After`).
4. `sql/001_schema.sql`: Định nghĩa các schema `raw`, `stg`, `mart`, `ops`, ràng buộc khóa/grain và quyền đọc `hub_reader`.
5. `commerce_hub/pipeline.py`: Advisory lock, lưu `raw.records` không ghi đè `first_seen_run_id`, kiểm định và công bố trong một transaction cùng `ops.checkpoints`.
6. `sql/002_marts.sql` & `sql/003_quality_checks.sql`: Các view tổng hợp không nhân bản số tiền và 14 bài kiểm tra chất lượng SQL.
7. `dashboard/`: 6 truy vấn SQL phục vụ Metabase (Sales Overview, Daily Net Sales, Cohort KPIs, Product SKU, Data Operations, Reconciliation).
8. `fixtures/` & `scenarios/`: Bộ fixture 3 đơn hàng kiểm tra tay và các kịch bản lỗi (`over_refund.csv`, `orphan_refund.csv`, `version_conflict_orders.json`).
9. `tests/`: Unit tests (`test_core.py`, `test_http_client.py`, `test_generate.py`) và PostgreSQL integration tests (`test_integration_db.py`).

## Chạy nhanh trên máy sạch

### 1. Sinh dữ liệu 10.000 đơn hàng

```bash
python -m commerce_hub generate --data-dir data --orders 10000 --seed 20261213
```

### 2. Khởi động PostgreSQL 17, Mock API và Metabase

```bash
cp .env.example .env
docker compose up -d --build postgres mock-api
```

*(Tùy chọn: chạy thêm Metabase UI trên cổng `3000`)*

```bash
docker compose up -d metabase
```

### 3. Chạy đồng bộ lần đầu và đối soát

```bash
docker compose run --rm pipeline python -m commerce_hub sync --full
docker compose run --rm pipeline python -m commerce_hub check
```

### 4. Kiểm tra Idempotency và Late-Arriving Refunds

Chạy lại `sync` — số đơn/refund và tổng tiền không đổi (`new_raw=0`):

```bash
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check
```

Thêm late refund và chạy incremental sync:

```bash
python -m commerce_hub add-late-refunds --data-dir data --count 5
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check
```

### 5. Thử kịch bản dữ liệu lỗi (Quarantine & Rollback)

```bash
docker compose run --rm pipeline python -m commerce_hub sync --refunds-csv /app/scenarios/over_refund.csv
```

Lệnh trên sẽ thất bại, ghi lỗi vào `ops.quarantine`, đánh dấu `ops.pipeline_runs` là `failed`, và giữ nguyên `ops.checkpoints` cũng như dữ liệu đã công bố trước đó.

## Chạy bộ kiểm thử (Unit + Integration DB)

Chạy toàn bộ unit tests và database acceptance suite trên `commerce_test`:

```bash
docker compose run --rm pipeline python -m unittest discover -s tests -v
```

## Thiết lập Dashboard trên Metabase

1. Mở Metabase tại `http://localhost:3000`.
2. Thêm kết nối PostgreSQL tới host `postgres`, port `5432`, database `commerce`, user `hub_reader`, password `hub_reader_password`.
3. Tạo 6 SQL questions từ thư mục `dashboard/` (`01_sales_overview_kpis.sql` đến `06_reconciliation.sql`), chạy thử với date constants để đối soát.
4. Thay phần `params` CTE sang biến Metabase: `{{date_from}}::date`, `{{date_to}}::date`, `NULLIF({{channel}}, 'all')::text` (đặt giá trị mặc định cho date và `all` cho channel).
5. Gắn date filter riêng cho tab **Sales Overview** (event date) và tab **Orders & Products** (original paid-order cohort date).

## Tài liệu tham khảo thêm

- Định nghĩa KPI chi tiết: [KPI_DEFINITIONS.md](docs/KPI_DEFINITIONS.md)
- Case study tiếng Anh: [CASE_STUDY_EN.md](docs/CASE_STUDY_EN.md)
