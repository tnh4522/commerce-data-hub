# Đối soát tại checkpoint và đọc bù

Dùng bản sao ổn định của nguồn trong suốt lần kiểm tra. PostgreSQL bảo đảm các truy vấn đọc cùng một snapshot nhưng không khóa tệp bên ngoài. Chạy từ thư mục dự án sau khi đã dựng image và đồng bộ.

```bash
docker compose run --rm -T pipeline python -m commerce_hub check
docker compose run --rm -T pipeline python -m commerce_hub check --json
```

Hai lệnh trên chỉ đọc. Kết quả gồm `run_id`, mốc loại trừ `window_upper`, thời điểm kiểm tra `checked_at` và trạng thái riêng của KPI tại checkpoint, lịch sử công bố và toàn nguồn. Theo mặc định, mã thoát 0 cho biết các phần thực sự được kiểm tra đều đạt. Tác vụ cần xác nhận đã bắt kịp nguồn nên dùng tài khoản pipeline và chạy lệnh sau.

```bash
docker compose run --rm -T pipeline python -m commerce_hub check --require-current --json
```

`--require-current` trả mã 1 nếu kiểm tra lỗi hoặc thiếu bằng chứng cho `CURRENT`, kể cả khi có dòng chờ. Kết hợp thêm `--acceptance` để yêu cầu manifest và 10.000 đơn của bộ demo. Dùng chung với `--changes` hoặc `--sql-only` là lỗi tham số (mã 2).

| checkpoint_status | snapshot_status | Diễn giải và xử lý |
|---|---|---|
| PASS | CURRENT | Phiên bản đủ điều kiện, chi tiết staging, bằng chứng công bố, tổng tiền và các mart đều khớp. Không có dòng chờ trong snapshot cung cấp. |
| PASS | PENDING | Đúng tại checkpoint. Chạy lại `sync` khi mốc chốt vượt các thời điểm đang chờ. |
| FAIL | DRIFT | Xem `differences`, `failed_checks` và `reconciliation_errors` trước khi đọc bù. |
| FAIL | UNKNOWN | Khi có `publication_issue`, dừng ghi và xác minh điểm công bố theo hướng dẫn bên dưới. |
| PASS | DRIFT | KPI hiện hành đúng nhưng lịch sử xung đột hoặc manifest sai. Tra `history_issues` và `reconciliation_errors`. |
| PASS | UNKNOWN | KPI khớp nhưng thiếu quyền hoặc bằng chứng để xác minh lịch sử. |
| UNKNOWN | UNKNOWN | Chưa đủ bằng chứng về toàn nguồn. Xem `scope` và các mục `SKIP`. Từng ID đã kiểm vẫn có thể báo lỗi. |

### Xác minh điểm công bố trước khi đọc bù

Sau khi lấy khóa ghi và khởi tạo schema, cả `sync` lẫn `sync --full` dùng [view kiểm tra điểm công bố](../sql/006_publication_guard.sql) trước khi tính cửa sổ. Lệnh `check` đọc cùng view trong giao dịch chỉ đọc, kể cả khi dùng `--sql-only`. [Dashboard vận hành](METABASE_HANDOFF.md) cũng lấy lượt công bố từ view này.

Checkpoint phải trỏ tới lượt thành công có `run_id` lớn nhất và cùng `window_upper`. Hai lượt thành công có thể cùng biên trên. Một lượt lỗi mới hơn không làm mất hiệu lực lượt thành công trước. Nếu chưa có lần thành công, staging và lịch sử được chấp nhận đều rỗng và chưa có checkpoint, pipeline được phép nạp lần đầu, kể cả khi đã có raw của một lần thất bại.

Với mỗi đơn và khoản hoàn trong staging, đối chiếu mã lượt, thời gian nguồn và hash với phiên bản được chấp nhận gần nhất của ID đó. `updated_at` phải **nhỏ hơn** biên trên của chính lượt ghi bản này. Phép kiểm dùng hash đã lưu, chưa xác minh từng cột thành phần của dòng hàng hay mọi bản raw cũ.

| Mã trong `publication_issue.code` | Bằng chứng cần kiểm tra |
|---|---|
| `GUARD_UNAVAILABLE` | Chưa có view khi chạy check. Kiểm tra phiên bản schema trước khi tiếp tục. |
| `MISSING_CHECKPOINT` | Đã có dữ liệu công bố hoặc lượt thành công nhưng mất checkpoint. |
| `INVALID_RUN`, `STALE_RUN` | Lượt được trỏ tới không tồn tại, chưa thành công hoặc đã có lượt thành công mới hơn. |
| `CUTOFF_MISMATCH` | So `checkpoint_upper` với `latest_upper`, kể cả khi mã lượt khớp. |
| `STAGING_CUTOFF` | So `updated_at` với `published_upper` của lượt ghi dòng. Bằng biên trên cũng là lỗi. |
| `STAGING_RUN`, `MISSING_VERSION` | Kiểm tra lượt ghi staging, trạng thái lượt và sự tồn tại của bản được chấp nhận. |
| `STAGING_TIMESTAMP`, `STAGING_HASH` | Đối chiếu ID, thời gian và hash với lịch sử cùng nguồn, cùng phiên bản. |

Khi lỗi, writer ghi một lượt thất bại với cửa sổ rỗng, mã `PUBLICATION_ERROR` và chẩn đoán trong `ops.quarantine` trước khi gọi API hoặc đọc CSV. Check vẫn chạy 14 kiểm định SQL, trả mã 1, để trống `run_id` và `window_upper`. Khi dùng `--record`, bằng chứng lỗi nằm trong `coverage.publication_issue` và không gắn với checkpoint nghi ngờ. View trả một lỗi mỗi lần, ưu tiên lỗi checkpoint.

```sql
SELECT run_id, window_upper, issue FROM ops.publication_guard;
SELECT run_id, status, window_lower, window_upper, error_message
FROM ops.pipeline_runs ORDER BY run_id DESC LIMIT 10;
SELECT check_id, checked_at, coverage->'publication_issue' AS issue
FROM ops.reconciliation_runs WHERE coverage->>'publication' = 'FAIL'
ORDER BY check_id DESC LIMIT 10;
```

**Xử lý sự cố**

1. Tạm dừng lịch ghi và giữ bản nguồn, log, checkpoint cùng các bảng lịch sử để điều tra. Không tự đặt lại checkpoint hay sửa giờ staging cho khớp.
2. Đối chiếu với lượt thành công và [bộ sao lưu đã xác minh](RECOVERY.md). Phục hồi trên DB riêng, kiểm lại view và chạy `check --require-current --json` với bộ nguồn đúng thời điểm sao lưu. Nếu còn lỗi, giữ dừng ghi.
3. Sau khi xác nhận điểm công bố, đối chiếu nguồn mới, đọc bù bằng `sync --full` nếu cần và chạy lại `check --require-current --record --json`. Kiểm tra cả KPI và ID trên dashboard trước khi mở lại lịch. Trong fixture, bản sửa tăng 100 cent phải đưa doanh số từ 4.200 lên 4.300 cent đúng một lần. Lượt kế tiếp có `new_raw=0`.

**Nâng cấp và hoàn tác.** Sao lưu trước. Trên DB đã có migration 004 và 005, có thể áp dụng riêng `sql/006_publication_guard.sql` bằng chủ schema trong giao dịch để kiểm tra trước khi đồng bộ. Script tạo lại view, không sửa dữ liệu. Với mốc 20, quyền đọc được cấp riêng qua [SQL 007](METABASE_HANDOFF.md#chuyển-quyền-bi). Lệnh `sync` cũng cài view khi khởi tạo schema. Cập nhật thẻ Metabase bằng image cùng phiên bản. Khi cần quay lại, giữ dừng ghi trên DB nghi ngờ, khôi phục image và định nghĩa thẻ trước mốc 17. Có thể giữ view bổ sung. Chỉ chạy lại sau khi xác minh checkpoint độc lập.

### Chi tiết staging

Khi có nguồn, `check` so từng trường đã chuẩn hóa với phiên bản đủ điều kiện mới nhất theo ID. `coverage` tách kết quả từng bảng khỏi tổng tham chiếu và các mart.

| Bảng | Trường được kiểm ngoài khóa và hash phiên bản |
|---|---|
| `stg.orders` | Khách, kênh, trạng thái, giờ tạo, thanh toán, cập nhật, tiền tệ, phí giao hàng, thuế và tổng tiền |
| `stg.order_items` | Đơn chứa dòng, SKU, tên sản phẩm, số lượng, đơn giá và giảm giá |
| `stg.refunds` | Đơn, dòng, tiền tệ, trạng thái, số tiền, giờ hoàn và cập nhật, kể cả khoản hoàn chưa thành công |

`detail_counts` đếm từng trường sai hoặc từng hàng thiếu, thừa trong phạm vi so sánh. Mỗi bảng có tối đa 10 ví dụ trong `reconciliation_errors`, chỉ ghi ID và tên trường hoặc loại lỗi. Bảng bỏ qua sẽ vắng mặt trong `detail_counts`. Các chênh lệch KPI vẫn có số đo riêng.

Ví dụ với ba đơn mẫu, đổi giá và giảm giá của `ITM0000001` từ 1.000 và 200 thành 1.100 và 400 cent vẫn cho 1.800 cent tiền hàng. Dù 14 kiểm định SQL đều đạt và doanh số là 4.200 cent, `stg.order_items` báo hai trường sai, checkpoint `FAIL` và snapshot `DRIFT`.

### Lịch sử công bố

`sync` và `check` cùng đối chiếu loại nguồn, ID, thời điểm UTC, hash và chủ dòng hàng trên **tất cả** các bản đủ điều kiện trước khi chọn bản mới nhất. Chỉ bản đã công bố giữ chỗ. Bản từng bị từ chối hay đang chờ có thể được sửa và gửi lại. Xem [quy tắc lịch sử](ACCEPTED_HISTORY.md).

| `history_status` | Ý nghĩa trong phạm vi nguồn đã cung cấp |
|---|---|
| `PASS` | Các khóa đủ điều kiện đã được kiểm, có đủ bằng chứng hiện hành trong phạm vi kiểm tra. Với tệp thay đổi hoặc thiếu nguồn, trạng thái toàn nguồn vẫn là `UNKNOWN`. |
| `FAIL` | Có xung đột phiên bản, chủ dòng hoặc lỗi bằng chứng công bố. Lệnh trả mã 1. Tra `source`, `id`, `updated_at`, `published_run_id` trong `history_issues`. Khi đổi chủ dòng, xem thêm `owner_id` và `claimant_id`. |
| `UNKNOWN` | Không thể kiểm đủ. Xem `history_note`, lỗi đọc tệp hoặc `UNVERIFIED_LEGACY` cho khóa cũ chưa có bằng chứng công bố. Tài khoản đối soát còn quyền đọc staging nhưng thiếu quyền raw vẫn kiểm được KPI. `hub_reader` chỉ đọc báo cáo tổng hợp và không chạy được `check`. |
| `SKIP` | Chỉ chạy SQL, chưa có checkpoint hoặc không có tệp nguồn. |

`--acceptance` yêu cầu lịch sử `PASS` và vẫn cho phép `PENDING` nếu các phần khác đạt. Khi gặp bản cũ sai hash, đối chiếu với bản đã công bố và yêu cầu bản sửa có thời điểm mới hơn. Không ghi đè lịch sử.

Sau khi view 006 xác nhận phiên bản được chấp nhận và lượt công bố, hai truy vấn theo lô kiểm tra bằng chứng từ staging. Khi kiểm toàn nguồn, truy vấn xét các bản hiện hành trong DB. Với tệp thay đổi hoặc thiếu nguồn, phần này chỉ xét ID đủ điều kiện được cung cấp. Bản chờ chưa công bố chưa cần có lịch sử. `history_issue_count` đếm các vấn đề tìm thấy, `history_issues` giữ tối đa 10 ví dụ.

| Dấu hiệu | Ý nghĩa |
|---|---|
| `MISSING_VERSION` hoặc `STAGING_*` | View 006 bác phiên bản hiện hành. Khi kiểm cùng tệp nguồn, lịch sử cũng báo `FAIL`. Không dùng cutoff này để kết luận về snapshot. |
| `MISSING_RAW`, `RAW_AFTER_PUBLICATION`, `RAW_PAYLOAD_MISMATCH` | Thiếu raw, quan sát đầu sau lượt công bố hoặc hash tính lại từ payload khác hash đã công bố. ID cũ được cắt khoảng trắng như migration 004. Quan sát đầu có thể thuộc lượt lỗi hay lượt đã hoãn khoản hoàn. |
| `MISSING_ITEM_OWNER`, `ITEM_OWNER_MISMATCH`, `ITEM_OWNER_RUN_MISMATCH`, `ITEM_RUN_MISMATCH` | Dòng hiện hành cần đúng chủ, lượt ghi nhận chủ phải từng công bố đơn, lượt ghi dòng phải khớp lượt ghi đơn. Chủ cũ vẫn được giữ khi dòng đã bị thay thế. |
| `UNVERIFIED_LEGACY` | Quan sát cũ chưa có bằng chứng công bố hoặc thiếu raw cho lượt bắt đầu trước khi áp dụng migration 004. Giữ `UNKNOWN` nếu không có lỗi khác. |

Nếu thiếu bằng chứng, dừng ghi, lưu báo cáo JSON và đối chiếu bản sao đã kiểm chứng trên DB riêng. Không tạo lại lịch sử từ raw quan sát. Kiểm tra này không thể khôi phục mọi phiên bản đã biến mất khỏi cả nguồn và DB. Có thể hoàn tác mốc 18 bằng image trước, giữ nguyên schema và quyền. Chỉ mở lại lịch sau khi xác minh dữ liệu.

### Đo riêng bước đối soát

Đo trên Docker riêng với PostgreSQL 17 và Python 3.12. Sau một lần nạp đủ, dùng `time.perf_counter()` quanh ba lần gọi liên tiếp `run_check(..., require_current=True)`, không ghi audit, không xóa cache. Đếm lời gọi `psycopg.Cursor.execute` trong hàm, gồm cả `SET`, loại trừ lệnh quản lý giao dịch nội bộ của driver. Thời gian gồm kết nối, đọc tệp, đối soát và tính KPI. Không tính sinh dữ liệu, đồng bộ hay khởi động container.

| Nguồn | Số lần gọi SQL mỗi lượt | Thời gian ba lượt (giây) | Trung vị (giây) | Doanh số (cent) |
|---|---:|---|---:|---:|
| Ba đơn mẫu, chốt 05/10/2026 00:00 UTC | 17 | 0,050 · 0,043 · 0,039 | 0,043 | 4.200 |
| 10.000 đơn, seed 20261213, chốt 14/12/2026 00:00 UTC, thêm `acceptance=True` | 17 | 2,348 · 2,175 · 1,906 | 2,175 | 86.270.000 |

Cả sáu lượt đều đạt `CURRENT`, mỗi bảng có 0 sai lệch. Số truy vấn giữ nguyên ở hai kích thước. Lượng dữ liệu đọc và chi phí tính lại hash vẫn tăng theo số bản hiện hành.

### Chọn đúng phạm vi

- `check` mặc định coi `orders.json` và `refunds.csv` là hai tệp đầy đủ. Có thể dùng fixture ba đơn mà không cần manifest. `--acceptance` yêu cầu thêm manifest đầy đủ và 10.000 đơn đã công bố.
- Nếu tệp chỉ chứa thay đổi, dùng `check --changes --data-dir <thư_mục>`, kể cả khi có cả hai tệp. Lệnh chỉ kiểm ID được cung cấp và bỏ qua manifest, tổng tham chiếu và các mart toàn nguồn. Chỉ từ nội dung tệp không thể xác định chắc chắn phạm vi của nguồn.
- Khi thiếu một tệp hoặc có ID đã công bố bị thiếu trong snapshot, phạm vi là `incomplete`. Nếu nguồn chỉ giữ phiên bản tương lai của ID đã công bố, cần bản nguồn cũ để xác minh tại checkpoint. `--sql-only` bỏ qua toàn bộ tệp.

### Kiểm tra snapshot đơn trước khi lọc thời gian

[Mock API](../commerce_hub/mock_api.py) và `check` dùng chung [quy tắc khóa](../commerce_hub/orders_contract.py). Mỗi `order_id` sau khi bỏ khoảng trắng hai đầu chỉ xuất hiện một lần trong `orders.json`. Kiểm tra toàn bộ tệp, kể cả đơn đúng hoặc sau `upper`, kể cả khi thiếu CSV. Dùng `--changes` nếu tệp chủ ý chứa nhiều phiên bản. CSV hoàn tiền vẫn được chứa nhiều phiên bản của một khoản hoàn. Xung đột cùng phiên bản vẫn bị kiểm tra trong các bản đủ điều kiện.

| Mã lỗi | Cách xử lý |
|---|---|
| `INVALID_SNAPSHOT` | Kiểm tra mảng JSON, đối tượng đơn, ID dạng chuỗi và giờ cập nhật có múi giờ. |
| `DUPLICATE_ORDER_ID` | Yêu cầu bản xuất có một dòng hiện hành cho mỗi ID, kể cả khi hai dòng giống hệt nhau hoặc khác giờ. |
| `VERSION_CONFLICT` | Cùng ID và cùng thời điểm UTC nhưng payload gốc khác nhau. Xác minh bản đúng với nguồn trước khi chạy lại. Lỗi này được ưu tiên nếu còn có phiên bản khác của ID đó. |

Ví dụ, thêm bản sao `ORD000001` vào cuối bộ 10.000 đơn. Lệnh `check --acceptance --require-current --json --record` trả mã 1, `scope=snapshot`, `snapshot_status=DRIFT` và `coverage["orders.json"]=FAIL`. SQL vẫn được kiểm tra. Các phép so toàn bộ báo cáo cần nguồn đơn hợp lệ sẽ hiện `SKIP`. Phần `source_counts.orders` trong JSON và bản ghi đối soát có dạng sau.

```json
{"rows":10001,"distinct_ids":10000,"error_code":"DUPLICATE_ORDER_ID","order_id":"ORD000001","field":"order_id"}
```

Sau khi xác minh và bỏ bản sao thừa, chạy lại cùng lệnh. Với bộ seed ban đầu đã công bố đủ, kết quả là `CURRENT` và 86.270.000 cent. Khởi động lại mock API nếu tệp mà dịch vụ đang dùng đã thay đổi.

### Khóa báo cáo và nhãn sản phẩm

`no_duplicate_keys` kiểm tra khóa đơn hàng, doanh số ngày, cohort và sản phẩm. Hai báo cáo cuối dùng ngày thanh toán tại Việt Nam, kênh và tiền tệ. Báo cáo sản phẩm có thêm SKU. Dòng trùng vẫn bị chặn khi mọi số đo bằng 0.

Danh mục demo dùng một tên cho mỗi SKU. Khi có snapshot đầy đủ, xem `coverage["stg.order_items"]` để đối chiếu SKU và tên theo mã đơn, mã dòng, rồi xem `coverage["mart.product_sales"]` để đối chiếu nhãn báo cáo. `--sql-only` phát hiện các nhãn không nhất quán trong database. Nếu cả staging và báo cáo cùng mang một tên sai, cần tệp nguồn để phát hiện sai lệch.

### Đọc kết quả theo nguồn

Trong `source_counts.orders` và `source_counts.refunds`, `rows` đếm số dòng đọc được, `distinct_ids` đếm số ID hợp lệ khác nhau trước khi lọc thời gian. Nếu không đọc được mảng đối tượng đơn, cả hai giá trị trong chẩn đoán snapshot là `null`. Khi so phiên bản, `eligible` đếm các dòng có `updated_at < upper`, `pending` đếm các dòng còn lại. So sánh staging theo phiên bản đủ điều kiện mới nhất của từng ID. Các bộ đếm dưới đây tính theo ID. Nguồn chưa kiểm có giá trị `null`.

| Dấu hiệu | Hành động |
|---|---|
| `missing` | ID đủ điều kiện chưa có trong staging. Với đơn trước `upper - 48 giờ`, kiểm tra API còn trả đơn rồi chạy `sync --full`. Đơn đúng biên 48 giờ và khoản hoàn trong CSV dùng `sync`. |
| `hash_mismatch` | Kiểm tra dữ liệu nguồn. Nếu bản nguồn mới hơn, dùng lệnh trong `action`. Nếu cùng giờ hoặc cũ hơn bản đã công bố, yêu cầu nguồn sửa với `updated_at` mới hơn. |
| `missing_from_source` | Kiểm tra tính đầy đủ của snapshot. Không tự xóa dòng khỏi staging khi thiếu trong CSV. |
| `unverifiable` | Chỉ thấy bản đang chờ của ID đã công bố. Lấy snapshot chứa bản tại checkpoint để đối soát. |

Chỉ chạy đọc bù sau khi xác minh đúng nguồn. Mock API nạp `orders.json` khi khởi động, nên nếu vừa sửa tệp demo cần khởi động lại dịch vụ này. Với API thật cần xác nhận nguồn vẫn hỗ trợ đọc lịch sử.

```bash
docker compose run --rm -T pipeline python -m commerce_hub sync --full --json
docker compose run --rm -T pipeline python -m commerce_hub check --json
```

`--full` mở rộng cửa sổ lấy đơn về epoch và vẫn áp dụng [quy tắc lịch sử công bố](ACCEPTED_HISTORY.md). Xác minh ID đã hết lệch, doanh số đúng theo cent và lượt kế tiếp trên cùng nguồn có `new_raw_versions=0`, `orders_published=0`, `refunds_published=0`.

### Ghi và tra cứu kết quả

[Migration 005](../sql/005_reconciliation.sql) tự chạy khi `sync` khởi tạo schema. Hãy sao lưu trước khi nâng cấp. Bộ đếm lịch sử chưa thu thập giữ giá trị NULL. Khi đồng bộ, CSV được đọc toàn bộ nên biết `refunds_pending`. API chỉ trả đơn trong cửa sổ nên cần snapshot để đếm đơn đang chờ.

Dùng `check --record --json` với tài khoản pipeline để lưu tóm tắt cả lần đạt và lần lỗi đối soát. Cờ này thêm một giao dịch ghi riêng sau phần đọc. Mỗi bản ghi gắn với chính lượt và mốc đã kiểm, kể cả khi có lượt mới công bố cùng mốc chốt. Trường `coverage` lưu kết quả lịch sử và điều kiện `require_current` nếu có. Các lần kiểm cũ có thể thiếu hai khóa này. Khi snapshot vi phạm quy tắc khóa, `source_counts.orders` lưu một mã lỗi, trường và ID liên quan nếu xác định được. Bản ghi cũ có thể thiếu các trường mới. Danh sách `differences` và `history_issues` chỉ có trong báo cáo trả về. Nếu gặp `RECORD_ERROR`, lệnh trả mã 1 và không xác nhận `check_id`. Hãy tra lượt và thời điểm đã kiểm trước khi thử ghi lại. Với `hub_reader`, dùng `SELECT * FROM mart.bi_operations ORDER BY run_id DESC`. Truy vấn chi tiết dưới đây dành cho chủ pipeline.

```sql
SELECT r.run_id, r.window_upper, r.orders_published, r.refunds_published,
       r.refunds_pending, c.checked_at, c.scope, c.passed,
       c.checkpoint_status, c.snapshot_status, c.coverage->>'history' AS history_status,
       c.coverage->>'require_current' AS require_current, c.source_counts
FROM ops.pipeline_runs r
LEFT JOIN ops.reconciliation_runs c ON c.run_id = r.run_id
WHERE r.status = 'success'
ORDER BY r.run_id DESC, c.checked_at DESC, c.check_id DESC
LIMIT 20;
```

### Kết quả kiểm chứng

Với seed 20261213, mốc chốt 2026-12-14 00:00 UTC và 10.000 đơn, lượt 1 công bố REF000001 ở 7.600 cent. Lượt 2 cập nhật cùng số tiền. Thêm lại bản cũ đã sửa thành 7.601 cent và tạo lại manifest vẫn cho tổng 86.270.000 cent. Kiểm tra phát hiện xung đột với lượt 1, giữ KPI lượt 2 ở `PASS`, ghi lịch sử `FAIL` và snapshot `DRIFT`. Ca ba đơn với 600 → 700 cent và bản cũ bị sửa thành 800 cent giữ doanh số 4.100 cent.

Trên nguồn sạch ở cùng lượt 2, đo `run_check(acceptance=True)` trên PostgreSQL 17 trong Docker bằng `time.perf_counter()`, bỏ một lượt làm nóng. Đếm câu SELECT qua cursor, không tính lệnh điều khiển giao dịch và thời gian khởi động container.

| Phiên bản | SELECT | Ba lần đo (giây) | Trung vị (giây) |
|---|---:|---|---:|
| Mốc 10 (`38cb755`) | 8 | 1,002 · 0,940 · 1,002 | 1,002 |
| Mốc 12 | 11 | 1,243 · 1,402 · 1,819 | 1,402 |

Ba truy vấn bổ sung kiểm phiên bản, chủ dòng và dữ liệu kế thừa theo lô. Chênh lệch trung vị 0,400 giây trên máy thử chỉ phản ánh ba mẫu này.

Trên PostgreSQL 17 với seed 20261213 và 5 khoản hoàn thêm bằng seed 9999, cả ba lần kiểm tra đều đạt tại checkpoint.

| Mốc chốt | Raw mới | Hoàn công bố | Hoàn chờ | Doanh số ròng (cent) |
|---|---:|---:|---:|---:|
| Đúng thời điểm cập nhật 5 khoản hoàn | 5 | 0 | 5 | 86.270.000 |
| Sau 1 giây | 0 | 5 | 0 | 86.250.150 |
| Sau 2 giây | 0 | 0 | 0 | 86.250.150 |

[Kiểm thử tích hợp](../tests/test_integration_db.py) còn mô phỏng đơn `ORD000003` ngoài cửa sổ 48 giờ. Đọc bù đưa doanh số từ 2.200 lên 4.200 cent và chạy lại không ghi trùng.
