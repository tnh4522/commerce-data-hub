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
4. Trở lại CSV hợp lệ, xác nhận lượt 5 rồi dừng và bật lại PostgreSQL, mock API, Metabase và database ứng dụng. Kiểm tra lại ID và truy vấn cả 14 thẻ đã lưu, bỏ qua cache. Không chạy lại provision sau khi khởi động.

Để kiểm tra khả năng khôi phục cả khi mất volume, chạy [diễn tập phục hồi](RECOVERY.md) với `-Recovery`. Bước này kiểm tra ID và truy vấn qua API trên bản sao trước mọi lần provision mới.

## Đọc tab Data Operations

Khi nâng cấp, sao lưu database ứng dụng và tạo bản sao riêng cho dashboard tùy chỉnh. Dựng lại image rồi chạy `sync` trước khi chạy `python dashboard/provision.py`. Bước khởi tạo schema tạo hoặc làm mới view `ops.quality_checks_v1` từ [bộ tên kiểm định của Python](../commerce_hub/quality.py). Các lượt cũ giữ nguyên kết quả đã lưu. Dashboard chỉ đối chiếu bằng chứng có sẵn với bộ tên v1, không chạy lại SQL trên dữ liệu quá khứ.

- **Latest attempt** cho biết lượt mới nhất. Fetched và Published lần lượt hiển thị số dòng đã lấy và số bản thực sự công bố, theo thứ tự đơn / hoàn.
- **Publication** chỉ hiển thị lượt và cutoff khi [điểm công bố hợp lệ](RECONCILIATION.md#xác-minh-điểm-công-bố-trước-khi-đọc-bù). Khi hiện `Invalid · CUTOFF_MISMATCH` hoặc mã lỗi khác, dừng ghi và kiểm tra `ops.publication_guard`. Lượt gần nhất vẫn có thể hiện `14/14 passed` ở cột bên trái. Cột Publication không dùng lại thời gian hoặc kết quả đối soát cũ. Khi chưa có lượt công bố, thẻ hiện `Not published`.
- Window start và Cutoff là biên đầu bao gồm và biên cuối loại trừ của cửa sổ lấy đơn. Mốc đầu của lần nạp đủ là Unix epoch. Giờ hiển thị theo `Asia/Ho_Chi_Minh`. Age tính từ lúc hoàn tất tới thời điểm thực thi truy vấn. Refunds waiting at sync đếm khoản hoàn chờ khi công bố.
- **Reconciliation** lấy lần `check --record` gần nhất khớp cả mã công bố lẫn cutoff. `Not recorded` nghĩa là chưa có bản ghi cho lượt này. History cho biết trạng thái đối chiếu lịch sử. Waiting orders / refunds đếm dòng chờ trong tệp lúc kiểm tra, có thể khác số chờ khi đồng bộ. `?` là số chưa xác định. Xem [quy tắc đối soát](RECONCILIATION.md).
- **Staging minus marts** hiển thị chênh lệch tiền theo cent. Số đơn chỉ có ý nghĩa trên dòng Paid cohort. **Sync history** hiển thị số lấy / số công bố cho từng nguồn cạnh cửa sổ, số bản raw mới và mã lỗi. Ví dụ `908 / 5` nghĩa là đọc 908 dòng hoàn, công bố 5 phiên bản.

| SQL checks | Cách đọc bằng chứng của từng lượt |
|---|---|
| `14/14 passed` | Đủ đúng 14 tên v1, mỗi tên một lần, có mô tả và không có lỗi. |
| `Failed` | Có ít nhất một kết quả thất bại. |
| `Incomplete` | Thiếu, thừa, trùng tên, sai tên hoặc kết quả đạt thiếu mô tả hay có số lỗi khác 0. |
| `No evidence` | Lượt thành công không có bản ghi kiểm định. |
| `Not run` | Lượt chưa thành công và chưa có kết quả SQL, ví dụ dừng ở bước chuẩn hóa. |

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

Tạm dừng đồng bộ, dựng lại image pipeline từ `1318076` (mốc 13), khôi phục định nghĩa mart từ bản này và chạy lại `python dashboard/provision.py` với cùng database Metabase. Nếu cần, khôi phục chiều rộng dashboard về chế độ cố định. Xác nhận các bộ lọc và tổng tiền trước khi tiếp tục đồng bộ. Giữ nguyên volume, lịch sử công bố, kết quả kiểm định và bảng đối soát.
