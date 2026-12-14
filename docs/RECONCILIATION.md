# Đối soát tại checkpoint và đọc bù

Dùng bản sao ổn định của nguồn trong suốt lần kiểm tra. PostgreSQL bảo đảm các truy vấn đọc cùng một snapshot nhưng không khóa tệp bên ngoài. Chạy từ thư mục dự án sau khi đã dựng image và đồng bộ.

```bash
docker compose run --rm -T pipeline python -m commerce_hub check
docker compose run --rm -T pipeline python -m commerce_hub check --json
```

Hai lệnh trên chỉ đọc. Kết quả gồm `run_id`, mốc loại trừ `window_upper`, thời điểm kiểm tra `checked_at` và hai trạng thái riêng. Mã thoát 0 cho biết các phần thực sự được kiểm tra đều đạt. Muốn xác nhận đã bắt kịp nguồn, kiểm tra thêm `snapshot_status == "CURRENT"`.

| checkpoint_status | snapshot_status | Diễn giải và xử lý |
|---|---|---|
| PASS | CURRENT | Phiên bản đủ điều kiện, tổng tiền và các mart khớp. Không có dòng chờ trong snapshot cung cấp. |
| PASS | PENDING | Đúng tại checkpoint. Chạy lại `sync` khi mốc chốt vượt các thời điểm đang chờ. |
| FAIL | DRIFT | Xem `differences`, `failed_checks` và `reconciliation_errors` trước khi đọc bù. |
| PASS | DRIFT | Đối chiếu tại checkpoint đạt nhưng manifest toàn nguồn có lỗi. Kiểm tra lại bộ tệp. |
| UNKNOWN | UNKNOWN | Chưa đủ bằng chứng về toàn nguồn. Xem `scope` và các mục `SKIP`. Từng ID đã kiểm vẫn có thể báo lỗi. |

### Chọn đúng phạm vi

- `check` mặc định coi `orders.json` và `refunds.csv` là hai tệp đầy đủ. Có thể dùng fixture ba đơn mà không cần manifest. `--acceptance` yêu cầu thêm manifest đầy đủ và 10.000 đơn đã công bố.
- Nếu tệp chỉ chứa thay đổi, dùng `check --changes --data-dir <thư_mục>`, kể cả khi có cả hai tệp. Lệnh chỉ kiểm ID được cung cấp và bỏ qua manifest, tổng tham chiếu và các mart toàn nguồn. Chỉ từ nội dung tệp không thể xác định chắc chắn phạm vi của nguồn.
- Khi thiếu một tệp hoặc có ID đã công bố bị thiếu trong snapshot, phạm vi là `incomplete`. Nếu nguồn chỉ giữ phiên bản tương lai của ID đã công bố, cần bản nguồn cũ để xác minh tại checkpoint. `--sql-only` bỏ qua toàn bộ tệp.

### Đọc kết quả theo nguồn

Trong `source_counts.orders` và `source_counts.refunds`, `eligible` đếm các dòng có `updated_at < upper`, `pending` đếm các dòng còn lại. So sánh staging theo phiên bản đủ điều kiện mới nhất của từng ID. Các bộ đếm dưới đây tính theo ID. Nguồn chưa kiểm có giá trị `null`.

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

Dùng `check --record --json` với tài khoản pipeline để lưu tóm tắt cả lần đạt và lần lỗi đối soát. Cờ này thêm một giao dịch ghi riêng sau phần đọc. Mỗi bản ghi gắn với chính lượt và mốc đã kiểm, kể cả khi có lượt mới công bố trong lúc đối soát. Tài khoản `hub_reader` dùng lệnh mặc định hoặc truy vấn sau.

```sql
SELECT r.run_id, r.window_upper, r.orders_published, r.refunds_published,
       r.refunds_pending, c.checked_at, c.scope, c.passed,
       c.checkpoint_status, c.snapshot_status, c.source_counts
FROM ops.pipeline_runs r
LEFT JOIN ops.reconciliation_runs c ON c.run_id = r.run_id
WHERE r.status = 'success'
ORDER BY r.run_id DESC, c.checked_at DESC, c.check_id DESC
LIMIT 20;
```

### Kết quả kiểm chứng

Trên PostgreSQL 17 với seed 20261213 và 5 khoản hoàn thêm bằng seed 9999, cả ba lần kiểm tra đều đạt tại checkpoint.

| Mốc chốt | Raw mới | Hoàn công bố | Hoàn chờ | Doanh số ròng (cent) |
|---|---:|---:|---:|---:|
| Đúng thời điểm cập nhật 5 khoản hoàn | 5 | 0 | 5 | 86.270.000 |
| Sau 1 giây | 0 | 5 | 0 | 86.250.150 |
| Sau 2 giây | 0 | 0 | 0 | 86.250.150 |

[Kiểm thử tích hợp](../tests/test_integration_db.py) còn mô phỏng đơn `ORD000003` ngoài cửa sổ 48 giờ. Đọc bù đưa doanh số từ 2.200 lên 4.200 cent và chạy lại không ghi trùng.
