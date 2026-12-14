# Commerce Data Hub & Sales Dashboard — hướng dẫn triển khai

Thiết kế ngày 13/12/2026 cho Trần Ngọc Huy. Mục tiêu là tạo bằng chứng năng lực Data Integration/SQL/BI, tận dụng kinh nghiệm ERP, CRM, e-commerce và API. Bộ khung đi kèm hỗ trợ học và triển khai; phần database/Docker cần chạy nghiệm thu trên máy có môi trường tương ứng.

## 1. Sản phẩm sẽ giải quyết việc gì?

Một cửa hàng có API đơn hàng và CSV hoàn tiền. Người quản lý cần biết số liệu bán hàng đúng, hoàn tiền thuộc giai đoạn nào, SKU/kênh nào đóng góp doanh số và dữ liệu cập nhật tới đâu. Sản phẩm gồm pipeline dữ liệu, các lớp SQL báo cáo, dashboard và bằng chứng chất lượng dữ liệu.

Đầu ra MVP:

- 10.000 đơn giả lập, hai kênh `web`/`marketplace`, một tiền tệ USD.
- API phân trang và CSV có cập nhật đến muộn.
- PostgreSQL lưu dữ liệu gốc, dữ liệu hiện hành, báo cáo và vận hành.
- Sáu truy vấn phục vụ dashboard Metabase.
- Các kịch bản chạy lại, lỗi dữ liệu, API lỗi, hoàn tiền đến muộn.
- README, định nghĩa KPI, test, video demo và case study.

Phiên bản tiếp theo có thể thêm connector thật, lịch chạy, cảnh báo, dimension chuẩn, snapshots lịch sử, dbt hoặc mô hình dự báo. Chọn tính năng dựa trên nhu cầu khách hàng sau khi hoàn thành MVP.

## 2. Stack và lý do chọn

| Thành phần | Công nghệ | Mục đích |
|---|---|---|
| Tạo nguồn và lấy dữ liệu | Python 3.12 | Học xử lý API, CSV, kiểu dữ liệu và lỗi |
| Mock API | Python standard library | Chủ động tạo phân trang, rate limit và lỗi |
| Data store | PostgreSQL 17 | SQL, transaction, constraint, upsert, JSONB |
| Báo cáo | SQL views trong `mart` | Dùng chung một định nghĩa KPI |
| BI | Metabase | Dành thời gian cho dữ liệu và insight; dựng dashboard từ SQL |
| Môi trường | Docker Compose | Chạy nguồn, pipeline, database và BI cục bộ |
| Kiểm thử | unittest + integration tests | Kiểm tra kết quả nghiệp vụ và cơ chế đồng bộ |

PostgreSQL 17 là phiên bản mục tiêu được chọn, không phải tuyên bố về phiên bản mới nhất. Cơ chế `ON CONFLICT` được mô tả trong tài liệu PostgreSQL [1]. Metabase có hướng dẫn Docker và kết nối PostgreSQL chính thức [4][5].

```mermaid
flowchart TD
    API["Orders API"] --> EX["Python extraction"]
    CSV["Refund CSV"] --> EX
    EX --> RAW["Raw version history"]
    RAW --> VAL["Normalize and validate"]
    VAL --> PUB["Staging transaction"]
    PUB --> DQ{"Quality checks pass?"}
    DQ -->|Yes| COMMIT["Commit data and checkpoint"]
    DQ -->|No| REJECT["Rollback and log failures"]
    COMMIT --> MART["SQL reporting views"]
    MART --> BI["Metabase dashboard"]
```

Trong code, normalization sử dụng payload vừa được lưu raw, không đọc lại raw từ database. Raw là lịch sử phiên bản để điều tra. Đây là ETL có bước giữ raw trước khi công bố dữ liệu đã chuẩn hóa; không cần gắn nhãn một kiến trúc dữ liệu lớn hơn phạm vi này.

## 3. Chốt hợp đồng dữ liệu trước khi code

### Đơn hàng

API trả một order cùng toàn bộ items của order đó. Các trường chính:

| Trường | Quy tắc |
|---|---|
| `order_id` | Khóa ổn định trong một cửa hàng |
| `customer_id` | Mã giả lập, không cần email/địa chỉ khách |
| `channel` | `web` hoặc `marketplace` |
| `status` | `paid`, `pending`, `cancelled` |
| `created_at`, `paid_at`, `updated_at` | ISO 8601 có timezone; chuẩn hóa UTC |
| `currency` | USD trong MVP |
| `shipping_cents`, `tax_cents`, `total_cents` | Số nguyên; phần trăm/float không dùng để lưu tiền |
| `items` | Snapshot đầy đủ, ít nhất một dòng |

Trong hợp đồng này, đơn `paid` vẫn là `paid` sau khi hoàn tiền; hoàn tiền được ghi riêng. `cancelled` là đơn chưa thanh toán. Khi kết nối hệ thống thực, cần map các trạng thái vào quy ước phân tích tương ứng.

Mỗi item có `item_id` duy nhất toàn nguồn, `sku`, `product_name`, `quantity`, `unit_price_cents`, `discount_cents`. `discount_cents` là giảm giá cho **cả dòng**, không phải mỗi sản phẩm. Ví dụ quantity=2, unit=1000, discount=200 thì giá trị hàng hóa của dòng là 1800 cents.

### Hoàn tiền

CSV có các cột:

```text
refund_id,order_id,item_id,currency,status,amount_cents,refunded_at,updated_at
```

`status` thuộc `succeeded`, `pending`, `failed`; chỉ succeeded ảnh hưởng tiền. Tất cả bản ghi hoàn tiền phải tham chiếu dòng của một đơn đã thanh toán, đúng currency và có thời điểm không trước payment. Refund trong MVP là tiền hàng, không gồm hoàn thuế hoặc shipping. Tổng succeeded refund trên một dòng không vượt giá trị hàng hóa ròng của dòng.

Mỗi `refund_id` gắn với một `order_id`. Khi sửa `item_id` của khoản hoàn đã công bố, gửi cùng lô bản mới hơn của đơn và bản mới hơn của khoản hoàn. Dòng đích phải thuộc snapshot mới của chính đơn đó. Thiếu một mã hoàn trong CSV không xóa khoản hoàn đã công bố. Xem [quy tắc thay dòng và cách phục hồi](docs/ACCEPTED_HISTORY.md#thay-dòng-hàng-đã-có-khoản-hoàn).

### Nguyên tắc phiên bản

Nguồn phải cập nhật `updated_at` khi payload thay đổi. Cùng ID, cùng thời điểm nhưng payload khác nhau là xung đột; pipeline dừng công bố dữ liệu để tránh lựa chọn tùy ý. Bản cũ đến sau không ghi đè bản mới. Cùng bản lặp lại được xử lý an toàn.

## 4. Mô hình dữ liệu và grain

Grain là ý nghĩa của một dòng dữ liệu. Xác định grain trước khi join để tránh nhân bản số tiền.

| Bảng/view | Một dòng tương ứng với |
|---|---|
| `raw.records` | Một phiên bản payload nguồn mới quan sát được |
| `stg.orders` | Một order ở phiên bản mới nhất đã công bố |
| `stg.order_items` | Một dòng hàng trong snapshot order hiện hành |
| `stg.refunds` | Một refund ở phiên bản mới nhất đã công bố |
| `mart.order_metrics` | Một đơn đã thanh toán, đã tổng hợp items/refunds riêng |
| `mart.daily_sales` | Một ngày sự kiện × kênh × currency |
| `mart.daily_order_cohorts` | Một ngày thanh toán gốc × kênh × currency |
| `mart.product_sales` | Một ngày thanh toán gốc × kênh × currency × SKU |
| `ops.pipeline_runs` | Một lần chạy pipeline |
| `ops.checkpoints` | Một mốc extract thành công của pipeline |
| `ops.quality_results` | Một kết quả kiểm tra của một lần chạy |
| `ops.quarantine` | Một lỗi theo dòng hoặc lỗi công bố theo batch |

```mermaid
erDiagram
    ORDERS ||--|{ ORDER_ITEMS : contains
    ORDERS ||--o{ REFUNDS : has
    ORDER_ITEMS ||--o{ REFUNDS : receives
    PIPELINE_RUNS ||--o{ RAW_RECORDS : first_observes
    PIPELINE_RUNS ||--o{ QUALITY_RESULTS : records
    PIPELINE_RUNS ||--o{ QUARANTINE : records
```

Raw lưu payload JSONB, source ID, source update time, hash và lần đầu quan sát phiên bản. Unique key chống ghi lặp phiên bản. Bản raw đã tồn tại không được gắn lại run_id ở lần sau; đây không phải snapshot đầy đủ của mọi request ở mọi run.

MVP dùng views trên staging đã được commit. Không cần lịch refresh riêng. Các con số thay đổi khi có phiên bản mới hoặc refund đến muộn. Để tái tạo đúng báo cáo “đã biết tại ngày X”, cần xây snapshot/as-of reporting ở giai đoạn tiếp theo.

## 5. KPI: tách ngày sự kiện và nhóm đơn

Đây là quy ước phân tích của dự án, cần được thống nhất với khách hàng khi dùng thật.

### Giá trị hàng hóa

```text
line_gross = quantity × unit_price
line_merchandise_sales = line_gross − line_discount
order_total = SUM(line_merchandise_sales) + shipping + tax
```

Lưu tiền bằng cents nguyên; tỷ lệ và AOV dùng NUMERIC khi chia. PostgreSQL phân biệt kiểu số chính xác và floating-point; NUMERIC phù hợp cho tính toán cần độ chính xác [2].

### Trang doanh số theo ngày sự kiện

```text
sales_in_period = giá trị hàng của các đơn có paid_at trong kỳ
refunds_in_period = refund succeeded có refunded_at trong kỳ
event_net_sales = sales_in_period − refunds_in_period
```

Một ngày chỉ có refund có thể có net sales âm. Không lấy chỉ số này chia cho số đơn thanh toán trong ngày để gọi là AOV.

### Trang nhóm đơn theo ngày thanh toán gốc

Chọn các đơn thanh toán trong kỳ, rồi tính mọi refund succeeded của chính các đơn đó đã biết tại lần đồng bộ thành công gần nhất.

```text
AOV trước hoàn = tổng tiền hàng sau discount / số đơn thanh toán
AOV sau hoàn đã biết = (tiền hàng − refund của nhóm đơn) / số đơn thanh toán
tỷ lệ đơn có hoàn = số order_id có ít nhất một succeeded refund / số đơn thanh toán
```

Hai refund của một order vẫn chỉ là một đơn có hoàn. Khi tổng hợp nhiều ngày, dùng SUM(tử số)/SUM(mẫu số), không lấy trung bình các AOV hoặc tỷ lệ hằng ngày. Mẫu số bằng 0 thì AOV/tỷ lệ là NULL, hiển thị chưa có dữ liệu.

### Ví dụ chuẩn để kiểm tra tay

| Đơn | Ngày thanh toán tại Việt Nam | Tiền hàng sau giảm | Thuế + shipping | Refund |
|---|---|---:|---:|---|
| ORD000001 | 30/09/2026 | $18 | $3,80 | $6 ngày 02/10 |
| ORD000002 | 01/10/2026 | $10 | $0 | Không |
| ORD000003 | 01/10/2026 | $20 | $0 | Không |

Tổng tiền hàng $48, hoàn $6, ròng $42; tiền thu theo header trước refund là $51,80. Event-day: 30/09 +$18; 01/10 +$30; 02/10 −$6. Nhóm đơn 30/09 có AOV trước hoàn $18, sau hoàn $12, tỷ lệ đơn hoàn 100%. Nhóm 01/10 có AOV $15. AOV trước hoàn toàn bộ là $48/3=$16.

Order 2 có timestamp nguồn `2026-09-30T18:00:00Z`, tương ứng 01:00 ngày 01/10 tại Việt Nam. Dùng `AT TIME ZONE 'Asia/Ho_Chi_Minh'` rồi mới lấy DATE [3].

## 6. Pipeline từng bước

### Extract

1. Lấy advisory lock để ngăn hai writer cùng chạy.
2. Đọc checkpoint thành công cuối; cố định thời điểm upper của lần chạy.
3. Đặt lower bằng checkpoint trừ 48 giờ; lần đầu hoặc `--full` đọc từ epoch.
4. Gọi API theo `[lower, upper)`, phân trang bằng keyset `(updated_at, order_id)`.
5. Đọc toàn bộ CSV vào bộ nhớ một lần.
6. Lưu phiên bản raw mới và số lượng đã lấy.

Nguồn mock là snapshot bất biến trong một process. Khi thay file orders cần restart API. API thật có thể thay đổi trong lúc phân trang; cần xác minh snapshot token, cursor và quy tắc consistency của nhà cung cấp khi viết connector thật.

### Normalize và validate

- Kiểm tra trường bắt buộc, enum, số nguyên, timezone và thứ tự timestamp.
- Kiểm tra header bằng tổng dòng + thuế + shipping.
- Chuẩn hóa currency, ID và timestamp.
- Chọn phiên bản mới nhất; phát hiện xung đột cùng version.
- Refund CSV được đọc đầy đủ để nhận các hàng đến muộn; version có updated_at từ upper trở đi chờ lần chạy sau.
- Có lỗi structural thì giữ thông tin quarantine và dừng lần công bố.

### Publish trong một transaction

1. Ghi các đơn mới hoặc có phiên bản mới hơn cùng toàn bộ dòng của từng đơn. Gắn `published_run_id` hiện tại cho cả dòng được giữ lại.
2. Ghi các khoản hoàn mới hoặc có phiên bản mới hơn, kể cả thay đổi tham chiếu dòng hợp lệ.
3. Chỉ xóa dòng thuộc đơn vừa cập nhật mà không được ghi ở lượt này. Khóa ngoại có hiệu lực trong suốt giao dịch.
4. Ghi lịch sử công bố và chủ dòng, rồi chạy 14 phép kiểm SQL.
5. Ghi kết quả kiểm tra, checkpoint và trạng thái thành công.
6. Commit đồng thời.

Nếu lỗi, rollback staging/checkpoint; raw đã lưu và metadata lỗi vẫn được giữ riêng. Mỗi truy vấn BI thấy trạng thái đã commit theo cơ chế transaction của PostgreSQL [6]. Các thẻ dashboard chạy truy vấn riêng có thể nằm hai phía của một lần commit; nếu cần snapshot nhất quán cho toàn bộ dashboard, mở rộng bằng publication version và bộ lọc version.

### Retry và recovery

HTTP 429/500/502/503/504 và lỗi kết nối được retry tối đa bốn lần; delay exponential có jitter, tôn trọng Retry-After với giới hạn. HTTP lỗi hợp đồng như 400/401/404 không retry mù quáng. Nếu chưa lấy xong nguồn thì chưa tiến checkpoint.

Lookback 48 giờ chỉ bao phủ một cửa sổ phục hồi. Thay đổi backdated hơn cửa sổ này cần `--full` hoặc cơ chế backfill phù hợp. CSV thiếu một refund ở lần sau không có nghĩa refund đó bị xóa; muốn xóa cần thêm tombstone/deletion contract.

## 7. Thiết kế dashboard

### Sales Overview — ngày sự kiện

Cards: tiền hàng, hoàn tiền, net sales, số đơn thanh toán. Biểu đồ đường daily net sales; biểu đồ so sánh kênh. Date filter điều khiển ngày sự kiện tại Việt Nam. Có thể thấy ngày âm do refund.

### Orders & Products — ngày thanh toán gốc

Cards: số đơn trong cohort, AOV trước/sau refund đã biết, tỷ lệ đơn có hoàn. Bảng SKU: units sold, tiền hàng, refund và cohort net sales. Chỉ số units sold chưa trừ số lượng hàng trả vì nguồn MVP chỉ có số tiền hoàn. Số đơn theo SKU không cộng được thành tổng đơn: một đơn có thể chứa nhiều SKU.

### Data Operations

Hiển thị run_id, trạng thái, window, thời gian chạy, số records lấy, số raw version mới, kết quả quality checks và chênh lệch reconciliation. Query reconciliation chỉ so sánh staging/marts nội bộ. Khi nghiệm thu dataset, so thêm với `manifest.json` và phép tính Python độc lập để phát hiện thiếu bản ghi ở cả staging lẫn marts.

### Tạo trên Metabase

1. Khởi động theo README; thêm kết nối PostgreSQL với `hub_reader`.
2. Tạo từng SQL question bằng các file trong `dashboard/`.
3. Chạy trước với date constants đã có để đối soát.
4. Đổi params thành `{{date_from}}::date`, `{{date_to}}::date`, `NULLIF({{channel}}, 'all')::text` khi cần filter; đặt channel mặc định `all`, date có giá trị mặc định.
5. Đặt loại hiển thị phù hợp. Một query trả nhiều số liệu có thể nhân bản thành nhiều question hoặc chọn field tương ứng cho từng card.
6. Gắn date filters riêng cho tab event và cohort; nhãn phải chỉ rõ ý nghĩa.

Metabase application DB giữ cấu hình/dashboard, tách với database `commerce` chứa dữ liệu nghiệp vụ. Tài liệu chính thức hướng dẫn thiết lập hai loại kết nối này [4][5].

## 8. Lệnh chạy và kịch bản demo

Đọc README để có chuỗi lệnh đầy đủ. Sau lần chạy đầu, thực hiện:

```bash
docker compose run --rm pipeline python -m commerce_hub sync --full
docker compose run --rm pipeline python -m commerce_hub check
```

Lần nạp lại không thay đổi số liệu. Tiếp theo thêm late refund bằng generator và chạy sync; historical event day thay đổi đúng. Thử dữ liệu sai ở thư mục scenarios trên một bản dữ liệu thử nghiệm, quan sát failed run/quarantine, checkpoint giữ nguyên và báo cáo vẫn dùng lần công bố tốt trước đó.

Integration tests dùng database riêng `commerce_test`, reset dữ liệu test rồi kiểm tra tiền, chạy lại, lỗi refund, checkpoint và xung đột version. Đừng báo integration passed nếu các bài này bị skip.

Compose dùng healthcheck kết hợp `depends_on: condition: service_healthy`, vì container đã chạy chưa đảm bảo PostgreSQL đã sẵn sàng nhận truy vấn [7].

## 9. Tiêu chí hoàn thành

| Hạng mục | Bằng chứng cần có |
|---|---|
| Dữ liệu chuẩn | 10.000 orders, số tiền khớp manifest và reference calculation |
| Idempotency | Nạp hai lần không đổi số order/refund hoặc tiền; chỉ có run log mới |
| Lỗi tài chính | Over-refund hoặc orphan làm run thất bại; dữ liệu công bố và checkpoint giữ nguyên |
| Late arrival | Refund đến muộn sửa đúng event day và paid-order cohort |
| Timezone | Order UTC sát nửa đêm được phân vào đúng ngày Việt Nam |
| API reliability | Pagination không bỏ sót ID, cursor lặp bị phát hiện; retry hữu hạn |
| SQL | Nhiều items + nhiều refunds không nhân doanh số |
| Dashboard | Metric labels, grain và filters thống nhất với KPI contract |
| Khả năng bàn giao | Máy sạch làm theo README và chạy được database acceptance suite |
| Portfolio | Video, case study tiếng Anh và bảng đo có điều kiện test |

Không đặt trước một tỷ lệ tiết kiệm hay thời gian xử lý rồi ghi lên CV. Đo cold run, incremental run, rerun trên máy của bạn và ghi rõ số dòng, cấu hình, phiên bản và trạng thái cache.

## 10. Backlog 40–60 giờ đề xuất

| Giai đoạn | Ước lượng | Bàn giao |
|---|---:|---|
| Đọc hợp đồng, chạy fixture ba đơn | 4–6h | Giải thích được KPI, timezone và nguồn |
| Chạy nguồn, Docker, schema | 6–8h | API, PostgreSQL, kết nối BI |
| Hiểu/hoàn thiện pipeline, chạy DB tests | 10–14h | Checkpoint, retry, upsert, rollback |
| SQL và đối soát | 6–10h | Các phép tính đúng cả trường hợp khó |
| Dashboard và phân tích | 6–10h | Hai trang business và một trang vận hành |
| Demo, tài liệu và case study | 8–12h | Bản portfolio có thể trình bày |

Tổng khoảng 40–60 giờ; bộ khung có thể giảm thời gian viết ban đầu nhưng bạn vẫn cần tự hiểu, chạy, sửa và bổ sung bằng chứng. Nếu Python còn mới, dành thêm thời gian cho đọc file, HTTP, exception, datetime và dict/list trước phần database.

## 11. Cấu trúc mã nguồn nên đọc theo thứ tự

1. `commerce_hub/generate.py`: nguồn synthetic và control totals.
2. `commerce_hub/core.py`: hợp đồng, normalize, reference metrics.
3. `commerce_hub/mock_api.py` và `http_client.py`: pagination/retry.
4. `sql/001_schema.sql`: khóa, grain và constraints.
5. `commerce_hub/pipeline.py`: raw, publication transaction và checkpoint.
6. `sql/002_marts.sql`, `003_quality_checks.sql`: aggregation và gate.
7. `dashboard/`: câu hỏi kinh doanh.
8. `tests/`: tình huống đúng/sai và bằng chứng.

## 12. Nguồn kỹ thuật chính thức

- [1] [PostgreSQL INSERT / ON CONFLICT](https://www.postgresql.org/docs/17/sql-insert.html)
- [2] [PostgreSQL numeric types](https://www.postgresql.org/docs/17/datatype-numeric.html)
- [3] [PostgreSQL date/time functions](https://www.postgresql.org/docs/17/functions-datetime.html)
- [4] [Metabase on Docker](https://www.metabase.com/docs/latest/installation-and-operation/running-metabase-on-docker)
- [5] [Metabase PostgreSQL connection](https://www.metabase.com/docs/latest/databases/connections/postgresql)
- [6] [PostgreSQL transaction isolation](https://www.postgresql.org/docs/17/transaction-iso.html)
- [7] [Docker Compose startup order](https://docs.docker.com/compose/how-tos/startup-order/)

Các quyết định về phạm vi, KPI, thời gian triển khai và cấu trúc portfolio là thiết kế đề xuất cho dự án này. Những số liệu synthetic không phải dữ liệu khách hàng hoặc bằng chứng tác động kinh doanh thực tế.
