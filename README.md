# Commerce Data Hub & Sales Dashboard

Pipeline dữ liệu tích hợp (Orders API + Refunds CSV -> PostgreSQL 17 -> Metabase) với cơ chế lưu lịch sử phiên bản thô (`raw`), chuẩn hóa/kiểm định hợp đồng dữ liệu, công bố nguyên tử (`stg`), 14 SQL quality checks (`ops`), và các lớp báo cáo tách biệt **Event-Day** và **Paid-Order Cohort** (`mart`).

**[Video demo mốc 20, 53 giây (MP4)](docs/demo/commerce-data-hub.mp4)** · [Ba trang Metabase và case study](docs/CASE_STUDY_EN.md) · [Kết quả và cách đo lại](docs/BENCHMARK.md)

Với 10.000 đơn giả lập, chạy lại cùng nguồn tạo **0 phiên bản raw mới**. Năm khoản hoàn đến muộn làm doanh số ròng giảm **198,50 USD**. Khi lô tiếp theo bị từ chối, dashboard vẫn hiển thị số liệu của lần công bố thành công gần nhất.

Trước khi chạy `sync` trên database cũ, hãy [sao lưu và thử nâng cấp lịch sử công bố](docs/ACCEPTED_HISTORY.md). Lượt đồng bộ đầu tiên tự áp dụng migration 004. Từ đó, pipeline phát hiện xung đột với phiên bản đã công bố và giữ chủ của cả những dòng hàng đã bị xóa khỏi đơn.

## Cấu trúc mã nguồn

1. `commerce_hub/generate.py`: Sinh dữ liệu synthetic (10.000 đơn hàng, kênh `web`/`marketplace`, `USD`), `refunds.csv`, `manifest.json` và tiện ích thêm late refund.
2. `commerce_hub/core.py`: Hợp đồng dữ liệu, chuẩn hóa UTC/cents, kiểm tra xung đột phiên bản và bộ tính toán đối soát độc lập bằng Python.
3. `commerce_hub/mock_api.py` & `commerce_hub/http_client.py`: Mock Orders API (chuẩn hóa snapshot bất biến, phân trang keyset `(updated_at, order_id)`) và HTTP client có retry hữu hạn (tối đa 4 lần với exponential backoff + jitter, tôn trọng `Retry-After`).
4. `sql/001_schema.sql` định nghĩa các schema và ràng buộc. [SQL 007](sql/007_dashboard_access.sql) giới hạn `hub_reader` ở năm view tổng hợp và cấp quyền đối soát riêng cho `hub_checker`.
5. `commerce_hub/pipeline.py`: Advisory lock, lưu `raw.records` không ghi đè `first_seen_run_id`, kiểm định và công bố trong một transaction cùng `ops.checkpoints`.
6. `sql/002_marts.sql` & `sql/003_quality_checks.sql`: Các view tổng hợp không nhân bản số tiền và 14 bài kiểm tra chất lượng SQL.
7. `dashboard/` gồm 6 truy vấn SQL và [script dựng dashboard](dashboard/provision.py) với 14 thẻ trên 3 trang Metabase.
8. `fixtures/` & `scenarios/`: Bộ fixture 3 đơn hàng kiểm tra tay và các kịch bản lỗi (`over_refund.csv`, `orphan_refund.csv`, `version_conflict_orders.json`).
9. `tests/` gồm kiểm thử nghiệp vụ, HTTP, sinh và bảo vệ tệp, cùng bộ tích hợp PostgreSQL và kiểm tra từ chối reset.

## Demo biệt lập trên PowerShell 7

Từ thư mục gốc, dùng Docker Compose hỗ trợ `!reset` và `!override`. Lệnh sau chạy tự động, kể cả khi các cổng 5432, 8080 và 3000 đang được dùng.

```powershell
pwsh -NoProfile -File ./scripts/demo.ps1
```

Thêm `-Recovery` để [diễn tập phục hồi từ bản sao](docs/RECOVERY.md) sau bước khởi động lại. Script kiểm tra bản sao hỏng, khôi phục hai database và bộ nguồn vào dự án thứ hai, rồi đối chiếu lịch sử, số cent và 14 thẻ qua API. Chế độ này chạy tự động và không dùng chung với `-Interactive`.

[Script](scripts/demo.ps1) tạo thư mục tạm, cấu hình từ `.env.example`, dữ liệu mẫu, tên dự án Compose và volume riêng. PostgreSQL và mock API chỉ dùng mạng nội bộ. Docker cấp cổng Metabase trên `127.0.0.1`. Python chạy bên trong container. Chế độ mặc định tạo tài khoản quản trị dùng một lần trên Metabase trống và chạy [kiểm thử API](tests/metabase_demo.py) qua `hub_reader`. Script dựng dashboard hai lần, kiểm tra ba lựa chọn kênh và ngày trống trên fixture ba đơn, rồi kiểm tra cùng dashboard với 10.000 đơn.

Sau khi nạp, chạy lại và thêm 5 khoản hoàn, lô lỗi ở lượt 4 phải giữ nguyên lượt 3 với cùng `upper` và 86.250.150 cent. Dùng lại CSV hợp lệ sẽ công bố lượt 5. Script dừng, khởi động lại các dịch vụ và đọc lại dashboard mà không dựng lại. Xem [quy trình bàn giao và phục hồi](docs/METABASE_HANDOFF.md). Bài kiểm thử Metabase chạy theo yêu cầu để giữ hai job CI trên mỗi PR.

Thêm `-Interactive` để chuyển sang chế độ thủ công, dừng sau từng bước và xem dashboard. Chế độ này bỏ qua bộ kiểm tra API tự động. Đợi Metabase khởi động tại URL được in ra, tạo tài khoản tạm rồi làm theo lời nhắc để dựng dashboard. Khi kết thúc hoặc gặp lỗi, script dọn dự án vừa tạo, bao gồm dữ liệu Metabase tạm. Nếu bị tắt cưỡng bức, xem tên `hubdemo…` và đường dẫn ở dòng đầu. Chỉ trong thư mục tạm tương ứng, xác nhận đúng dự án với `docker compose -p <tên> -f docker-compose.yml -f scripts/benchmark.compose.yml -f demo.yml ps` trước khi thay `ps` bằng `--profile tools down --volumes --rmi local`. Không chạy lệnh dọn từ thư mục làm việc chính.

## Chạy nhanh trên máy sạch

Dùng Python 3.12 và Docker Compose trong một checkout mới, với tên dự án Compose riêng và các cổng 5432, 8080, 3000 còn trống. Các lệnh dưới đây tạo `.env` và ghi dữ liệu mẫu vào `data/`. Nếu đã có cấu hình hoặc dữ liệu riêng, hãy giữ nguyên chúng và dùng thư mục khác cho demo.

Compose mặc định chỉ mở ba cổng trên `127.0.0.1`. Các giá trị trong `.env.example` dùng cho demo cục bộ. [Danh sách tệp cho phép khi build](.dockerignore) loại dữ liệu phát sinh, `.env`, bản sao lưu và log khỏi ngữ cảnh build.

### 1. Sinh dữ liệu 10.000 đơn hàng

```bash
python -m commerce_hub generate --data-dir data --orders 10000 --seed 20261213
```

`generate` từ chối nếu đã có bất kỳ tệp đích nào trong ba tệp `orders.json`, `refunds.csv`, `manifest.json`. Có thể dùng `--data-dir data-new` để tạo bộ khác. Compose thủ công vẫn đọc `./data`. Bộ sinh kiểm tra lại các tệp tạm rồi tạo liên kết cứng để tránh ghi đè ngay cả khi có tệp mới xuất hiện giữa chừng. Dùng hệ thống tệp hỗ trợ hard link.

### 2. Khởi động PostgreSQL 17, Mock API và Metabase

```bash
python -c "from pathlib import Path; Path('.env').open('xb').write(Path('.env.example').read_bytes())"
```

Đặt `READER_PASSWORD` trong `.env` trước khi tạo volume PostgreSQL mới. Compose dùng giá trị này để tạo tài khoản đọc `hub_reader` và cấu hình kết nối Metabase.

**Nâng cấp từ mốc 19 trở về trước.** Đọc [hướng dẫn chuyển quyền BI](docs/METABASE_HANDOFF.md#chuyển-quyền-bi) trước lần đồng bộ đầu tiên. `sync` áp dụng SQL 007 và thu hồi quyền cũ. Các thẻ lưu SQL cũ cần được cập nhật bằng `dashboard/provision.py` trong cùng đợt chuyển đổi. Dùng tài khoản pipeline hoặc tài khoản được cấp `hub_checker` để chạy `check`. Chỉ tài khoản pipeline ghi được kết quả với `--record`.

```bash
docker compose up -d --build --wait postgres mock-api
```

*(Tùy chọn: chạy thêm Metabase UI trên cổng `3000`)*

```bash
docker compose up -d metabase
```

### 3. Chạy đồng bộ lần đầu và đối soát

```bash
docker compose run --rm --build pipeline python -m commerce_hub sync --full
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

| Lệnh | Phạm vi kiểm tra |
|---|---|
| `check --acceptance` | Nghiệm thu 10.000 đơn đã công bố. Cần đủ `orders.json`, `refunds.csv`, `manifest.json` và mọi trường do bộ sinh dữ liệu ghi vào manifest. |
| `check` | Chạy 14 phép kiểm SQL và chẩn đoán ID lệch. Mặc định coi cặp tệp nguồn là snapshot đầy đủ để đối soát manifest và các mart. |
| `check --changes` | Đối chiếu riêng các ID có mặt trong tệp thay đổi. Trạng thái toàn nguồn là `UNKNOWN`. |
| `check --json` | Xuất kết quả máy đọc được. Lệnh `sync` cũng hỗ trợ `--json`. |
| `check --require-current` | Yêu cầu đủ hai nguồn, lịch sử đã kiểm và snapshot `CURRENT`. Có thể kết hợp với `--acceptance`. Không dùng chung với `--changes` hoặc `--sql-only`. |
| `check --record` | Ghi thêm một bản tóm tắt vào `ops.reconciliation_runs` sau khi kiểm tra. Cần quyền ghi và migration 005. |
| `check --sql-only` | Kiểm tra SQL và đọc tổng số liệu trong PostgreSQL, bỏ qua tệp cục bộ. |

Với `--data-dir`, trỏ tới bản sao ổn định của nguồn dùng cho lần đồng bộ cần kiểm tra. Lệnh đối chiếu mọi phiên bản đủ điều kiện với lịch sử công bố trước khi so bản mới nhất với staging và kiểm tra số liệu theo ngày Việt Nam, kênh, tiền tệ và SKU. Xem `history_status` và `history_issues` trong JSON khi KPI khớp nhưng lịch sử xung đột. Phiên đối soát thiếu quyền đọc raw sẽ thấy `UNKNOWN`. Tài khoản BI chỉ được xem báo cáo. Dùng tài khoản pipeline hoặc nhóm `hub_checker` khi nghiệm thu.

Lệnh đọc checkpoint và các báo cáo trong cùng một giao dịch chỉ đọc. Mốc `upper` thuộc `run_id` công bố thành công gần nhất. Chỉ các phiên bản có `updated_at < upper` được tính vào báo cáo. Manifest mô tả toàn bộ tệp nguồn, kể cả các dòng chờ lượt sau. Xem [quy tắc tính KPI](docs/KPI_DEFINITIONS.md).

Nếu thấy `checkpoint=PASS snapshot=PENDING`, hãy đợi mốc chốt vượt thời gian của bản đang chờ rồi chạy lại `sync`. Với đơn bị bỏ sót ngoài cửa sổ 48 giờ, dùng `sync --full` sau khi kiểm tra nguồn. Xem [cách đọc kết quả, đọc bù và tra lịch sử đối soát](docs/RECONCILIATION.md).

Để theo dõi từng bước trên dashboard, [dựng Metabase](#thiết-lập-dashboard-trên-metabase) ngay sau lần nạp đầu, giữ bộ lọc mặc định và làm mới trang sau mỗi lượt.

### 4. Kiểm tra Idempotency và Late-Arriving Refunds

Chạy lại `sync` — số đơn/refund và tổng tiền không đổi (`new_raw=0`):

```bash
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Thêm late refund và chạy incremental sync:

```bash
python -m commerce_hub add-late-refunds --data-dir data --count 5 --seed 9999
python -c "import time; time.sleep(2)"
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Chờ hai giây để `upper` vượt qua giây ghi refund. Kiểm tra `published(orders=0, refunds=5)` và `"net_sales_cents": 86250150` trong kết quả. Nếu mới thấy `new_raw=5` nhưng chưa công bố, kiểm tra đồng hồ máy và container rồi chỉ chạy lại `sync` và `check --acceptance`. Đừng thêm 5 dòng lần nữa.

### 5. Thử kịch bản dữ liệu lỗi (Quarantine & Rollback)

```bash
docker compose run --rm pipeline python -m commerce_hub sync --refunds-csv /app/scenarios/over_refund.csv
```

Lệnh trên trả mã 1, ghi lỗi vào `ops.quarantine` và đánh dấu lượt chạy là `failed` trong `ops.pipeline_runs`. Với seed `20261213`, đơn `ORD000001` đang chờ thanh toán nên pipeline từ chối khoản hoàn trước khi kiểm tra số tiền. Với fixture ba đơn, cùng tệp này kích hoạt lỗi hoàn vượt mức.

Chạy riêng lệnh sau và so sánh dòng `Published run_id` cùng mốc `upper` với bước 4. Cả hai phải giữ nguyên. Trên database mới theo đúng trình tự demo, lượt 4 thất bại và lượt 3 vẫn là lượt được công bố.

```bash
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

### 6. Khôi phục sau khi đồng bộ gặp lỗi

Trong demo, đường dẫn CSV lỗi chỉ áp dụng cho một lần chạy. Bỏ tham số `--refunds-csv` để sử dụng lại tệp đã đối soát. Trên nguồn thật, xác minh bản sửa trước khi chạy lại.

```bash
docker compose run --rm pipeline python -m commerce_hub sync
docker compose run --rm pipeline python -m commerce_hub check --acceptance --record
```

Xác nhận `run_id=5`, `snapshot=CURRENT` và doanh số ròng vẫn là 86.250.150 cent. Lỗi ở lượt 4 còn trong lịch sử.

**Khi ghi tệp bị gián đoạn.** `add-late-refunds` kiểm tra các chỉ số trong manifest cũ và bản mới trước khi thay CSV rồi thay manifest. Đây là hai thao tác riêng. Nếu bước thứ hai lỗi, công cụ khôi phục CSV cũ. Trong khi còn `.commerce-hub-write`, các lệnh ghi tiếp theo và bước đọc CSV sẽ từ chối chạy.

1. Xác nhận không còn tiến trình ghi, tạm dừng đồng bộ và sao lưu nguyên thư mục, kể cả tệp ẩn.
2. Nếu cả hai bản cũ trong `.commerce-hub-write/previous/` còn đầy đủ, lấy chúng cùng `orders.json` gốc sang thư mục trống để kiểm tra. Khi khởi tạo mới bị ngắt hoặc bản sao chưa đủ, tạo bộ mẫu ở thư mục mới hoặc dùng bản sao lưu đã biết. Không ghép CSV và manifest khác lượt.
3. Chỉ đưa bộ đã đối chiếu vào sử dụng sau khi xử lý thư mục ghi dở. Nếu thay snapshot đơn hàng, khởi động lại mock API. Chạy `sync` rồi `check --acceptance` cho bộ 10.000 đơn. Kiểm tra các ID hoàn trước khi thêm lại để tránh nhân đôi.

**Kiểm tra snapshot trước khi phân trang.** Mock API đọc toàn bộ `data/orders.json` một lần khi khởi động. Mỗi `order_id` chỉ được có một dòng hiện hành trong tệp, kể cả khi các dòng thuộc hai cửa sổ đồng bộ khác nhau. API sắp xếp và client kiểm tra thứ tự theo `(updated_at quy về UTC, order_id bỏ khoảng trắng hai đầu)`. Timestamp phải có múi giờ. Việc chuẩn hóa khóa giữ nguyên nội dung gốc để tính hash.

Nếu thiếu tệp, cả `/health` và `/orders` trả HTTP 503. Nếu snapshot vi phạm quy tắc dưới đây, `/health` trả 503 và `/orders` trả 422 ngay từ trang đầu. Dùng `curl -i http://localhost:8080/health` để xem `code`, `field` và `order_id` (có thể là `null`).

| Mã lỗi snapshot | Nguyên nhân |
|---|---|
| `INVALID_SNAPSHOT` | JSON lỗi, cấu trúc mảng hoặc dòng sai, ID không phải chuỗi có nội dung, hoặc `updated_at` không hợp lệ. |
| `DUPLICATE_ORDER_ID` | ID lặp với nội dung giống nhau hoặc với hai thời điểm cập nhật khác nhau. |
| `VERSION_CONFLICT` | Cùng ID và cùng thời điểm UTC nhưng hash của hai payload gốc khác nhau. |

Khởi động mock API chưa tạo lượt đồng bộ. Nếu `sync` đã tạo lượt và nhận lỗi 422 nêu trên, tra mã lỗi trong `ops.quarantine`. Cách ly tệp lỗi, đối chiếu với nguồn để giữ đúng một bản hiện hành cho mỗi ID, rồi chạy `docker compose restart mock-api`. Khi `/health` trả 200, chạy `sync` rồi `check`. Dùng `sync --full` nếu cần đọc lại các đơn cũ hơn cửa sổ 48 giờ. Với API bên ngoài, client kiểm tra các trang nhận được. Để phát hiện dòng bị nhà cung cấp bỏ qua, cần thêm tổng số dòng hoặc bằng chứng đối chiếu snapshot từ nguồn.

Mỗi lần đồng bộ đọc lại `refunds.csv`. Tệp cần có đủ tám cột như [CSV mẫu](fixtures/three_orders_refunds.csv), mỗi cột xuất hiện đúng một lần. Tệp chỉ có tiêu đề hợp lệ và snapshot đơn hàng `[]` đều được chấp nhận. Nếu thiếu CSV hoặc sai cấu trúc, hãy sửa nguồn rồi chạy lại `sync`.

**Trước khi nâng cấp volume đã có dữ liệu**, dùng phiên chỉ đọc của tài khoản pipeline để thống kê đơn vi phạm thứ tự thời gian. Lệnh dưới đây dùng cấu hình Compose mặc định.

```bash
docker compose exec -T -e PGOPTIONS="-c default_transaction_read_only=on" postgres psql -X -U hub_admin -d commerce -c "SELECT COUNT(*) AS bad_timestamps FROM stg.orders WHERE updated_at < created_at OR updated_at < paid_at"
```

Nếu có dòng vi phạm, đối chiếu với nguồn và yêu cầu bản sửa có `updated_at` mới hơn. Với đơn đã thanh toán, cần `created_at <= paid_at <= updated_at`. Pipeline không tự sửa ngày hoặc thay đổi ràng buộc trên bảng cũ.

| Mã lỗi khi đồng bộ | Cách kiểm tra và phục hồi |
|---|---|
| `PUBLICATION_ERROR` | Dừng ghi. Kiểm tra [điểm công bố](docs/RECONCILIATION.md#xác-minh-điểm-công-bố-trước-khi-đọc-bù) và bản sao đã xác minh trước khi đọc bù. Cả `sync` và `sync --full` đều dừng trước khi đọc nguồn. |
| `WINDOW_ERROR` | So sánh `upper` và `last_successful_upper` trong log, kiểm tra đồng hồ trước khi chạy lại. Cả nạp đủ và tăng dần đều từ chối mốc lùi. Có thể chạy lại cùng giây. |
| `VALIDATION_ERROR` | Tra ID và trường lỗi trong `ops.quarantine`. Ví dụ, sửa giá trị `--5` ở cột `amount_cents` theo chứng từ hoàn tiền rồi chạy lại. |
| `EXTRACT_ERROR` | Kiểm tra nguồn và phân trang. API phải trả đơn trong `[lower, upper)`, tăng nghiêm ngặt theo `(updated_at, order_id)` xuyên suốt các trang. Mỗi trang có `next_cursor` dạng chuỗi không rỗng hoặc `null` cho trang cuối. |
| `QUALITY_CONTRACT_ERROR` | So khớp [truy vấn SQL](sql/003_quality_checks.sql) với [bộ tên v1](commerce_hub/quality.py). Cả `sync` và `check` yêu cầu đủ 14 tên duy nhất, mô tả hợp lệ và `passed` đúng khi số lỗi bằng 0. |
| `QUALITY_CHECK_FAILED` | Bộ kết quả hợp lệ nhưng dữ liệu không đạt. Xem `check_name` và `failed_count` trong `ops.quality_results` theo `run_id`, sửa nguồn và chạy lại. |

Chỉ một lượt đồng bộ được giữ khóa ghi từ trước khi khởi tạo schema đến khi đóng kết nối. Khi gặp lỗi, tra `ops.pipeline_runs` và `ops.quarantine` theo `run_id` để xem giai đoạn, mã lỗi và bản ghi liên quan. Các phiên bản raw đã lưu giữ nguyên `first_seen_run_id`. Staging và checkpoint chỉ thay đổi khi công bố thành công. Nếu tiến trình bị ngắt, lượt kế tiếp sau khi lấy được khóa sẽ đánh dấu lượt còn `running` là `failed` với mã `INTERRUPTED`.

## Chạy bộ kiểm thử (Unit + Integration DB)

[Workflow GitHub Actions](.github/workflows/tests.yml) chạy hai job độc lập cho mỗi pull request. Job unit dùng Python 3.12. Job tích hợp dựng PostgreSQL 17 mới, kiểm tra đường từ chối reset, chạy toàn bộ vòng đời đồng bộ trên fixture ba đơn và nghiệm thu 10.000 đơn. Lỗi kết nối làm job tích hợp thất bại.

[Trình chạy test](tests/run_suite.py) tìm các module `test_*.py` trong `tests/` và thư mục con. Đặt tên `test_integration*.py` cho bài cần PostgreSQL. Các module còn lại chạy ở job unit. Job tích hợp luôn gọi riêng `tests.check_reset_guard` trước các module tích hợp.

**Database dành cho test.** Bài lifecycle đọc `current_database()` ngay trên kết nối sắp reset. Nếu tên chính xác là `commerce_test`, bài test xóa bốn schema `mart`, `stg`, `raw`, `ops` rồi dựng lại chúng. Hãy dùng một `commerce_test` dành riêng cho kiểm thử. Trong CI, tài khoản `commerce_ci` có quyền tạo schema trong `commerce_test` và chỉ được đọc bảng đánh dấu trong database thử thứ hai, `commerce_reset_probe`.

### Chạy hai job tương đương CI trên máy cá nhân

Từ thư mục gốc, dùng Python 3.12 để cài dependency và chạy unit test.

```powershell
python -m pip install -r requirements.txt
python -m tests.run_suite unit
```

Để chạy cả bài bảo vệ reset và bài lifecycle, mở một phiên PowerShell ở thư mục gốc. Tạo PostgreSQL 17 dùng một lần trên cổng local 55432.

```powershell
$env:READER_PASSWORD = 'ci-reader'
docker run --rm --detach --name commerce-pr-db -p 127.0.0.1:55432:5432 -e POSTGRES_PASSWORD=local-bootstrap -e READER_PASSWORD postgres:17
docker exec commerce-pr-db pg_isready -h 127.0.0.1 -U postgres -d postgres
```

Khi `pg_isready` trả `accepting connections`, chạy hai script khởi tạo theo thứ tự dưới đây trên cluster mới. Bộ test đăng nhập riêng bằng `hub_reader` để kiểm tra sáu câu SQL và các thẻ dashboard.

```powershell
docker cp docker/init-db.sql commerce-pr-db:/tmp/init-db.sql
docker exec commerce-pr-db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f /tmp/init-db.sql
docker cp tests/ci_databases.sql commerce-pr-db:/tmp/ci_databases.sql
docker exec commerce-pr-db psql -X -v ON_ERROR_STOP=1 -U postgres -d postgres -f /tmp/ci_databases.sql
$env:TEST_DATABASE_URL = 'postgresql://commerce_ci:ci-test@127.0.0.1:55432/commerce_test'
python -m tests.run_suite integration
```

Kiểm tra tất cả các bài báo `ok`, sau đó dừng container dùng một lần và đóng phiên PowerShell.

```powershell
docker stop commerce-pr-db
```

Với môi trường Compose của dự án đã khởi tạo ở phần chạy nhanh, có thể chạy unit test và bài lifecycle bằng lệnh sau. Bài kiểm tra riêng cho `commerce_reset_probe` dùng quy trình CI ở trên.

```bash
docker compose run --rm --build pipeline python -m unittest discover -s tests -v
```

## Thiết lập Dashboard trên Metabase

Compose ghim Metabase `v0.65.9.4`. Các thẻ vận hành cần [migration 005](sql/005_reconciliation.sql), [view kiểm tra điểm công bố](sql/006_publication_guard.sql) và view `ops.quality_checks_v1` do `sync` tạo từ [14 tên kiểm định](commerce_hub/quality.py). Sau khi chạy `sync` thành công bằng image mới và `check --record`, chạy `docker compose up -d metabase`, mở [Metabase](http://localhost:3000) và tạo tài khoản quản trị nếu đây là lần đầu. Có thể bỏ qua bước thêm nguồn dữ liệu trong trình thiết lập.

```bash
docker compose run --rm --no-deps --build pipeline python dashboard/provision.py
```

Nhập email và mật khẩu quản trị Metabase tại lời nhắc. Script tạo kết nối **Commerce Hub (hub_reader)**, xác nhận tài khoản PostgreSQL đang dùng, rồi tạo bộ sưu tập và dashboard **Commerce Data Hub**. Mở đường dẫn `/dashboard/<id>` được in ra ở địa chỉ Metabase trên. Chạy lại lệnh để cập nhật truy vấn, bố cục và bộ lọc của dashboard do script quản lý. Nếu muốn tự chỉnh sửa, hãy tạo bản sao trước.

Với volume PostgreSQL đã tồn tại, dùng mật khẩu hiện tại của `hub_reader` trong `.env`. Muốn đổi mật khẩu, chạy `docker compose exec postgres psql -U hub_admin -d commerce` với tên quản trị và database tương ứng, nhập `\password hub_reader`, rồi cập nhật `.env` và kết nối đã có trong Metabase. Script khởi tạo PostgreSQL chỉ chạy khi tạo volume.

| Trang | Bộ lọc và cách đọc |
|---|---|
| Sales Overview | Chọn khoảng **Event date** theo ngày thanh toán hoặc phát sinh hoàn tiền tại Việt Nam. Các thẻ hiển thị số đơn đã thanh toán, tiền hàng, hoàn tiền và doanh số ròng. Hai biểu đồ so sánh doanh số theo ngày và theo kênh. |
| Orders & Products | **Paid date** chọn nhóm đơn theo ngày thanh toán gốc. AOV sau hoàn gồm mọi khoản hoàn thành công đã biết. Số lượng theo SKU là số bán ra. |
| Data Operations | **Sync history** hiển thị hai biên cửa sổ và số dòng lấy / công bố cho từng nguồn. **Publication** hiển thị lượt thành công và số hoàn chờ lúc đồng bộ. **Reconciliation** hiển thị lịch sử và số dòng chờ khi đối soát đúng lượt và mốc chốt đó. Dấu `?` biểu thị số chưa biết. |

Hai trang kinh doanh dùng chung bộ lọc **Channel** gồm `all`, `web`, `marketplace`. Bộ lọc ngày riêng của từng trang mặc định từ 01/09 đến 30/11/2026. Với [fixture ba đơn](docs/KPI_DEFINITIONS.md), doanh số ròng lần lượt là 42, 22 và 20 USD. Chọn cả hai đầu khoảng ngày sự kiện là 02/10 để thấy −6 USD. Đặt lại kênh `all`, chọn ngày thanh toán 30/09 để thấy AOV sau hoàn 12 USD. Khoảng ngày trống cho 0 đơn và AOV trống. Sau một lượt hoàn vượt mức, **Latest attempt** hiển thị `failed` và **Publication** vẫn trỏ tới lượt thành công trước đó.

## Tài liệu tham khảo thêm

- Định nghĩa KPI chi tiết: [KPI_DEFINITIONS.md](docs/KPI_DEFINITIONS.md)
- Case study tiếng Anh: [CASE_STUDY_EN.md](docs/CASE_STUDY_EN.md)
