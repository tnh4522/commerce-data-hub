# Kiểm chứng và bàn giao dashboard Metabase

## Chạy lại từ mã nguồn sạch

Dùng Docker Compose hỗ trợ `!reset` và `!override`, PowerShell 7 và đồng hồ máy đồng bộ. Từ thư mục gốc chạy lệnh sau.

```powershell
pwsh -NoProfile -File ./scripts/demo.ps1
```

[Script](../scripts/demo.ps1) dùng tên dự án ngẫu nhiên, volume PostgreSQL 17 mới, database ứng dụng trống và Metabase v0.65.9.4 ghim theo digest trong [Compose](../docker-compose.yml). Script tạo tài khoản quản trị tạm để gọi API. Mọi thẻ đều đọc dữ liệu qua `hub_reader`. Dịch vụ Metabase chỉ mở cổng trên loopback. Thư mục và volume tạm được dọn sau khi chạy.

[Kiểm thử API](../tests/metabase_demo.py) chạy theo yêu cầu. Hai job PR vẫn chỉ cần Python và PostgreSQL. Chạy demo khi sửa SQL dashboard, ánh xạ tham số, bố cục, script provision hoặc phiên bản Metabase. Dùng `-Interactive` khi cần tự thao tác trên giao diện, sau khi đã chạy bộ kiểm tra tự động.

### Kết quả mong đợi

1. Với fixture ba đơn, chạy [provision](../dashboard/provision.py) hai lần. Bộ sưu tập do script quản lý có một dashboard, ba tab và 14 thẻ. ID của dashboard, tab, câu hỏi và vị trí thẻ giữ nguyên. Các truy vấn đi qua thẻ đã lưu trên dashboard và ánh xạ tham số của Metabase.
2. Bộ lọc `all`, `web`, `marketplace` cho doanh số ròng tương ứng 42, 22, 20 USD và 3, 2, 1 đơn cohort. Ngày sự kiện 02/10/2026 ghi nhận −6 USD. Nhóm thanh toán 30/09 có AOV sau hoàn 12 USD. Ngày 01/09 không có AOV.
3. Dùng kết nối demo 10.000 đơn riêng, vẫn qua `hub_reader`. Sau khi từ chối lô lỗi, chạy provision hai lần trên bộ sưu tập hiện có. Kiểm tra ba báo cáo và các giá trị trên thẻ vận hành.
4. Trở lại CSV hợp lệ, xác nhận lượt 5 rồi dừng và bật lại PostgreSQL, mock API, Metabase và database ứng dụng. Kiểm tra lại ID và số liệu từ thẻ đã lưu, bỏ qua cache. Không chạy lại provision sau khi khởi động.

## Đọc tab Data Operations

- **Latest attempt** cho biết lượt mới nhất. `Not run` nghĩa là chưa ghi nhận kết quả SQL. `Incomplete` báo bộ kết quả chưa đủ. `Failed` báo có phép kiểm thất bại. `14/14 passed` yêu cầu đủ 14 kết quả đạt với tên riêng biệt.
- **Publication** đọc lượt thành công mà checkpoint trỏ tới. Cutoff là biên loại trừ của thời gian nguồn. Published là thời điểm pipeline ghi nhận hoàn tất ở cuối giao dịch công bố. Cả hai hiển thị theo giờ Việt Nam (UTC+7). Age tính từ lúc hoàn tất tới thời điểm thực thi truy vấn. Làm mới dashboard để cập nhật.
- **Reconciliation** lấy lần `check --record` gần nhất khớp cả mã công bố lẫn cutoff. `Not recorded` nghĩa là chưa có bản ghi cho lượt này. Xem cả phạm vi và trạng thái snapshot trước khi kết luận. `?` là số dòng chưa xác định. Số hoàn chờ lúc sync có thể khác với tệp ở lần kiểm tra sau. Xem [quy tắc đối soát](RECONCILIATION.md).
- **Staging minus marts** hiển thị chênh lệch tiền theo cent. Số đơn chỉ có ý nghĩa trên dòng Paid cohort. Dùng **Sync history** để tra mã lỗi và số phiên bản thực sự công bố.

## Diễn tập lô lỗi và phục hồi

Kết quả trên môi trường riêng ngày 14/12/2026, seed 20261213 và 9999. Các ID sau áp dụng cho lần chạy trên database mới.

| Lượt | Tình huống | Raw mới | Hoàn công bố | Lượt đang công bố | Doanh số ròng (cent) |
|---|---|---:|---:|---:|---:|
| 1 | Nạp đủ | 10.903 | 903 | 1 | 86.270.000 |
| 2 | Cùng dữ liệu | 0 | 0 | 2 | 86.270.000 |
| 3 | Năm khoản hoàn đến muộn | 5 | 5 | 3 | 86.250.150 |
| 4 | Từ chối REF900001 | 1 | 0 | 3 | 86.250.150 |
| 5 | Dùng lại CSV hợp lệ | 0 | 0 | 5 | 86.250.150 |

Khi gặp lỗi, thay số 4 bằng mã lượt vừa thất bại. Truy vấn sau chạy được với quyền đọc.

```sql
SELECT r.run_id, r.status, r.new_raw_versions, r.orders_published, r.refunds_published,
       q.error_code, q.source_id, q.error_message,
       c.run_id AS published_run, c.last_successful_upper
FROM ops.pipeline_runs r
LEFT JOIN ops.quarantine q ON q.run_id = r.run_id
LEFT JOIN ops.checkpoints c ON c.source_name = 'commerce_hub'
WHERE r.run_id = 4;
```

Với seed demo, REF900001 tham chiếu đơn ORD000001 chưa thanh toán. Pipeline dừng ở `VALIDATION_ERROR` trước bước SQL. Số bản raw tăng từ 10.908 lên 10.909, quarantine tăng từ 0 lên 1. Staging vẫn có 10.000 đơn, 16.841 dòng và 908 khoản hoàn. Checkpoint giữ nguyên mã lượt và thời gian. Cả ba báo cáo chênh 0 cent.

Xác minh bản sửa với bên cung cấp dữ liệu. Trong demo, bỏ tham số ghi đè CSV lỗi rồi chạy `sync` và `check --acceptance --record`. Với dữ liệu ngoài demo, dùng `check --record` cùng snapshot đầy đủ. Xác nhận lượt công bố mới, kết quả kiểm định, số tiền và số dòng chờ. Lịch sử lỗi của lượt 4 phải còn nguyên. Xem [ảnh lúc lỗi](demo/data-operations.png) và [ảnh sau phục hồi](demo/recovered.png).

## Quay lại phiên bản trước

Trước khi nâng cấp hệ thống đang dùng, sao lưu database ứng dụng Metabase và tạo bản sao riêng cho các thẻ tùy chỉnh. Mốc 10 dùng schema của mốc 9. Để quay lại, dừng đồng bộ, dựng lại image pipeline từ `46e1e8b` và chạy lại `python dashboard/provision.py` trong container pipeline với cùng database Metabase. Xác nhận các bộ lọc và tổng tiền trước khi tiếp tục đồng bộ. Giữ nguyên volume, lịch sử công bố và bảng đối soát.
