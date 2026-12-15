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

## Chuyển quyền BI

Ở mốc 20, [SQL 007](../sql/007_dashboard_access.sql) cấp `hub_reader` quyền dùng schema `mart` và đọc đúng năm view. Các view do chủ schema tạo. Bảng sau liệt kê cột nguồn cho [sáu truy vấn](../dashboard) và [14 thẻ](../dashboard/provision.py).

| SQL và thẻ | View trong mart | Dữ liệu đọc |
|---|---|---|
| 01 · 4 thẻ tổng quan, 02 · 2 biểu đồ | `bi_daily_sales` | `event_date_vn`, `channel`, `paid_orders`, `merchandise_sales_cents`, `refunds_cents`, `event_net_sales_cents` |
| 03 · 4 thẻ cohort | `bi_daily_order_cohorts` | `paid_date_vn`, `channel`, `paid_orders`, `refunded_orders`, `merchandise_sales_cents`, `known_refunds_cents`, `cohort_net_sales_cents` |
| 04 · 1 bảng sản phẩm | `bi_product_sales` | Ngày thanh toán, kênh, `sku`, `product_name`, `units_sold` và ba cột tiền như SQL 03 |
| 05 · 2 thẻ vận hành | `bi_operations` | 50 lượt gần nhất, mã lượt và mốc công bố, thời gian, trạng thái, số lượng, kết quả SQL và lần đối soát đúng lượt. Chỉ hiện mã lỗi đã cho phép hoặc `OTHER`. |
| 06 · 1 bảng chênh lệch | `bi_reconciliation` | Tổng đơn, tiền hàng, hoàn tiền và chênh lệch theo cent trên toàn nguồn cho ba báo cáo |

`hub_checker` là nhóm `NOLOGIN` dành cho người được phép xem chi tiết, kể cả mã khách và raw để tính lại hash. Nhóm này có quyền đọc phục vụ `check --require-current`, không có quyền ghi audit, sửa staging hoặc đọc nội dung cách ly. Không cấp nhóm này cho Metabase. Tài khoản pipeline chịu trách nhiệm `sync` và `check --record`.

1. Giữ kết nối và dashboard cũ trong khi thử trên [bản phục hồi riêng](RECOVERY.md). Sao lưu cả hai DB, lưu phiên bản image, cấu hình thẻ, thành viên role và quyền hiện có. Trong `psql`, lưu kết quả `\du+`, `\dn+`, `\dp stg.*`, `\dp mart.*`, `\dp ops.*`, `\dp raw.*` và `\ddp` ở nơi hạn chế truy cập.
2. Cluster mới tạo nhóm qua `docker/init-db.sql`. Với volume cũ, quản trị viên kiểm tra tên role trước, chạy `CREATE ROLE hub_checker NOLOGIN` nếu chưa có và cấp nhóm cho tài khoản đối soát đã được duyệt. Kiểm tra `hub_reader` không là chủ đối tượng, superuser hay thành viên nhóm có quyền rộng.
3. Từ bản mốc 19 đã có đủ view, áp dụng `sql/007_dashboard_access.sql` bằng đúng chủ schema trong giao dịch. Có thể dùng `BEGIN`, `\i sql/007_dashboard_access.sql` rồi `ROLLBACK` để thử, áp dụng lại và `COMMIT` trên bản sao. Với bản cũ hơn, dùng bước khởi tạo schema của `sync` sau khi sao lưu. SQL 007 thu hồi các quyền cũ và quyền mặc định do chủ chạy lệnh đã cấp. Kiểm tra riêng mọi quyền qua `PUBLIC`, nhóm khác hoặc chủ tạo bảng khác.
4. Dựng lại image. Chỉ với đường nâng cấp thẻ cũ, chạy lại `dashboard/provision.py` trên bản thử rồi thử từng bộ lọc và các thẻ vận hành. Khi phục hồi bản mốc 20, kiểm tra dashboard đã lưu **trước** khi chạy provision. Dùng [bài thử đăng nhập trực tiếp](../tests/reader_access.py) để kiểm tra năm view, sáu SQL, các truy vấn bị từ chối và quyền ghi.
5. Khi kết quả khớp, tạm dừng đồng bộ, chuyển quyền và cập nhật thẻ trong cùng đợt bảo trì. Nếu thẻ lỗi quyền, kiểm tra đúng DB, tài khoản, SQL 007 và SQL lưu trong thẻ. Tránh cấp lại quyền đọc cả schema. Nếu `check` báo thiếu quyền, xác minh nhóm `hub_checker` trên kết nối đối soát riêng.

**Các cột vận hành dùng trong thẻ**

- Trạng thái lượt chạy dùng `run_id`, `status`, `mode`, `window_lower`, `window_upper`, `duration_seconds`, `orders_fetched`, `refunds_fetched`, `orders_published`, `refunds_published`, `new_raw_versions`, `quarantine_count`, `check_result` và `error_code`.
- Trạng thái công bố dùng `published_run_id`, `published_at`, `published_lower`, `published_upper`, `publication_error`, `age_seconds`, `published_checks` và `pending_at_sync`. Phần đối soát dùng `check_id`, `checked_at`, `scope`, `audit_passed`, `checkpoint_status`, `snapshot_status`, `history_status`, `pending_orders` và `pending_refunds`.
- Bảng chênh lệch dùng `diff_paid_orders` cùng chín cột `diff_…_cents`, gồm ba phép so tiền hàng, hoàn tiền và doanh số ròng cho từng báo cáo `daily`, `cohort`, `product`. Xem [danh sách cột đầy đủ của hai view](../sql/007_dashboard_access.sql) cho phần bổ sung trong SQL độc lập.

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

Khi gặp lỗi, thay số 4 bằng mã lượt vừa thất bại. BI xem mã lỗi trong `mart.bi_operations`. Truy vấn chi tiết sau dành cho chủ pipeline trong phiên chỉ đọc. Không đưa thông báo lỗi gốc vào thẻ hay log chia sẻ.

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

Nếu thẻ sai, giữ dừng ghi. Hoàn tác giao dịch chưa commit hoặc chuyển lại bộ DB, role, quyền, thẻ và image tương thích đã kiểm tra trước đó. Đối chiếu checkpoint, ID, lịch sử và tổng tiền trước khi mở lại đồng bộ. Bản trước SQL 007 có quyền đọc rộng hơn, cần hạn chế người dùng trong thời gian xử lý. Giữ bản mới để đối chiếu mọi phát sinh sau thời điểm sao lưu.
