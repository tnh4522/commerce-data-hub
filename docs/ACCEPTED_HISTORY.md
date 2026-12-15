# Lịch sử công bố và nâng cấp database

Lần `sync` đầu tiên sau khi cập nhật sẽ chạy [migration 004](../sql/004_accepted_history.sql) trên cả database mới và volume cũ. Hãy dừng các tiến trình ghi và thử phục hồi bản sao lưu trước khi nâng cấp volume đang dùng. Pipeline giữ khóa ghi khi chạy migration trong giao dịch khởi tạo schema và ghi phiên bản 4 vào `raw.schema_migrations`. Giao dịch này hoàn tất trước khi đọc nguồn. Một lượt lấy dữ liệu thất bại sau đó vẫn giữ schema mới.

## Khi một phiên bản đến lại

- [Pipeline](../commerce_hub/pipeline.py) lưu dữ liệu nhận được vào `raw.records` trước khi kiểm định nghiệp vụ. Cột `first_seen_run_id` luôn trỏ tới lần thấy đầu, kể cả khi lần đó lỗi hoặc khoản hoàn chưa đến hạn.
- [Bộ kiểm tra lịch sử](../commerce_hub/history.py) so sánh mọi đơn trong cửa sổ API và mọi khoản hoàn có `updated_at < upper` với `raw.accepted_versions` trước khi chọn bản mới nhất. Cùng loại nguồn, ID chuẩn và thời điểm UTC mà khác hash sẽ gây `VERSION_CONFLICT`, kể cả khi staging đã có bản mới hơn. Gửi lại nguyên bản cũ giữ nguyên dữ liệu hiện hành.
- `raw.item_owners` giữ mã đơn đầu tiên đã biết của mỗi `item_id`. Xóa dòng khỏi đơn vẫn giữ quan hệ này. Chuyển dòng sang đơn khác gây `VALIDATION_ERROR`. Khi gặp xung đột, tra `ops.quarantine` theo `run_id`, sửa nguồn rồi chạy lại.
- Chỉ các phiên bản thực sự ghi vào staging mới được ghi vào lịch sử. Lịch sử, staging, kết quả kiểm định thành công và checkpoint cùng commit. Nếu công bố thất bại, bản sửa của phiên bản chưa từng công bố có thể dùng lại thời điểm cũ. Khi sửa phiên bản đã công bố, nguồn phải cấp `updated_at` mới hơn.

### Thay dòng hàng đã có khoản hoàn

Một `refund_id` chỉ thuộc một đơn. Có thể sửa `item_id` của khoản hoàn đã công bố khi cùng lô có đủ hai phiên bản với `updated_at` mới hơn bản tương ứng trong staging. Cả hai phải lọt vào cửa sổ đồng bộ. Dòng đích phải thuộc chính đơn đó. Việc chỉ thay số tiền hoặc trạng thái hoàn vẫn tuân theo quy tắc phiên bản thông thường.

Ví dụ với [ba đơn mẫu](../fixtures/three_orders_orders.json), thay `ITM0000001` của `ORD000001` bằng `REPLACEMENT`. Trong [CSV hoàn tiền](../fixtures/three_orders_refunds.csv), giữ mã `REF000001`, đơn và số tiền 600 cent, đổi dòng sang `REPLACEMENT`. Đặt `updated_at` của cả đơn và khoản hoàn là `2026-10-05T00:00:00Z` sau khi nạp bản gốc với mốc chốt cùng thời điểm. Khởi động lại mock API và đồng bộ với mốc chốt sau thời điểm này. Nếu đơn đã nằm ngoài cửa sổ 48 giờ, dùng `sync --full`.

Pipeline kiểm tra trạng thái cuối của toàn lô trước khi ghi. Mọi khoản hoàn đã biết vẫn cần dòng hợp lệ, kể cả khi CSV thiếu mã hoàn hoặc bản sửa đang chờ. Chỉ các khoản hoàn thành công được cộng vào hạn mức của dòng đích. Khi ghi, pipeline thêm dòng đích, chuyển tham chiếu rồi mới xóa dòng cũ trong các đơn vừa cập nhật. Chủ của mã cũ vẫn nằm trong `raw.item_owners`.

Nếu lô bị từ chối, xem `source_id`, `error_code` và `error_message` trong `ops.quarantine`. Đối chiếu tất cả khoản hoàn liên quan trước khi thử lại. Khi cần quay lại image cũ, giữ nguyên lịch sử và bản nguồn trước thay đổi, tạm dừng các lô cần chuyển tham chiếu vì image cũ có thể xóa dòng quá sớm.

### Khi bản chuyển dòng chưa qua giờ chốt

CSV có thể chứa bản mới của một khoản hoàn với `updated_at >= upper`. Trước khi ghi staging, [pipeline](../commerce_hub/pipeline.py) so bản chờ mới nhất của từng mã với khoản hoàn sẽ có hiệu lực tại mốc chốt. Nếu bản chờ cần chuyển sang dòng khác có trong phiên bản đơn sắp công bố, cả lô dừng với `PENDING_REFUND_MOVE`. Cách này giữ phiên bản đơn cho lần chạy tiếp theo. Quy tắc dựa vào thời điểm cập nhật, độc lập với giá trị cột `status` của khoản hoàn.

| Tình huống | Kết quả |
|---|---|
| Dòng cũ còn hoặc bị thay, dòng mới có trong đơn, khoản chuyển đúng biên hoặc muộn hơn | Giữ nguyên checkpoint, staging, chủ dòng và lịch sử công bố. Raw lưu những bản đã nhận. |
| Khoản chuyển trước biên, đơn cũng mới và nằm trong cửa sổ | Công bố cả hai cùng giao dịch sau khi kiểm tra chủ đơn, dòng đích và hạn mức. Lỗi SQL hoàn tác cả hai. |
| Nhiều khoản hoàn cùng đơn hoặc nhiều đơn trong lô | Chỉ cần một bản chuyển đang chờ để dừng cả lô. Thông báo nêu số mã cần chuyển và thời điểm muộn nhất phải vượt qua. |
| Khoản hoàn mới chưa có phiên bản tại mốc chốt, hoặc chỉ thay tiền hay trạng thái trên cùng dòng | Không giữ đơn vì khoản chờ này. Chỉ bản đủ điều kiện mới tham gia tính tiền. |
| Bản chờ mới hơn hủy việc chuyển dòng | So bản mới nhất theo thời gian, bất kể thứ tự CSV. Nếu lô chứa các bản mâu thuẫn cùng giờ về việc chuyển, xử lý `VERSION_CONFLICT`. Khi đủ điều kiện, mọi phiên bản vẫn phải qua kiểm tra xung đột. |
| Nguồn sửa bản chưa công bố hoặc bỏ mã hoàn khỏi CSV tiếp theo | Kiểm lại theo tệp mới. Không phát lại từ raw hay suy ra xóa. Khoản đã công bố vẫn cần dòng hợp lệ, kể cả khi thiếu mã trong CSV. |
| Dòng đích chưa có trong phiên bản đơn đang xét | Cần phiên bản đơn khác chứa dòng đích. Nếu dòng hiện hành đã mất, kiểm tra tham chiếu vẫn từ chối lô. |
| Đổi sang đơn khác, vượt hạn mức hoặc thiếu đơn mới khi khoản chuyển đã đủ điều kiện | Từ chối lô. Yêu cầu nguồn sửa theo hợp đồng. |

**Ca C5 trên ba đơn mẫu.** Các giờ sau tính theo UTC tháng 10/2026. Sau khi chốt lúc 00:00 ngày 05, tách đơn `ORD000001` thành dòng cũ 1.000 cent và dòng `NEW` 800 cent lúc 01:00 cùng ngày. Khoản `REF000001` 600 cent chuyển sang `NEW` lúc 00:00 ngày 06. Trên bản trước mốc 19, chốt đúng lúc đó công bố riêng đơn và cả hai lần nạp đủ ngày 07 và 08 đều thiếu đơn mới. Với bản sửa, lượt 2 dừng, giữ lượt 1 và ghi hai quan sát mới. Chốt ngày 07 với cùng nguồn công bố một đơn và một khoản hoàn, giữ 4.200 cent và một tham chiếu `NEW`. Lượt chạy lại có `new_raw=0`.

**Cách xử lý**

1. Tra `ops.quarantine` theo `run_id`. Khi gặp `PENDING_REFUND_MOVE`, xem ID khoản hoàn, đơn, dòng cũ, dòng mới và mốc `upper >` trong `error_message`. Lượt có trạng thái `failed`, hai bộ đếm công bố bằng 0. Khi chuẩn hóa xong CSV, `refunds_pending` đếm mọi dòng chưa đến hạn, kể cả các dòng không cần chuyển.
2. Giữ đủ cặp phiên bản ở nguồn. Chờ giờ chốt vượt hẳn mốc ghi trong lỗi rồi chạy `sync`. Nếu giờ cập nhật đơn trước checkpoint thành công gần nhất trừ 48 giờ, dùng `sync --full`. Sau đó chạy `check --require-current --json` trên snapshot đầy đủ, đối chiếu mã lượt, tham chiếu và số tiền.
3. Nếu CSV chuyển dòng chỉ xuất hiện sau khi đơn đã công bố, nạp đủ cũng không làm phiên bản đơn cũ trở thành mới. Yêu cầu nguồn phát hành lại đơn có dòng đích với `updated_at` mới hơn và cung cấp lại khoản chuyển chưa công bố trong cùng lô. Không tự đổi giờ trong DB.

**Tác động và hoàn tác.** Trong [bài thử hai đơn](../tests/test_integration_db.py), thay đổi kênh của đơn độc lập cũng phải đợi. Khi dữ liệu hợp lệ, lượt sau công bố cả hai đơn và một khoản hoàn mà không thêm raw. Giữ một checkpoint chung cho đến khi có thể theo dõi riêng các đơn bị trì hoãn. Nếu phải quay lại image cũ, dừng các lô chuyển dòng trước, giữ bản nguồn và lịch sử, rồi yêu cầu xuất lại cặp phiên bản như trên. Mốc này không đổi schema hoặc quyền.

### Lần nhận có thời gian nguồn sai

Nếu API trả đơn có ID hợp lệ nhưng `updated_at` sai, pipeline giữ đơn gây lỗi và dừng ở `EXTRACT_ERROR`. Với CSV, lỗi thời gian nguồn được phát hiện khi chuẩn hóa. Từ phiên bản 4, mỗi payload sai thời gian có `source_updated_at IS NULL`, nhận diện theo loại nguồn, ID và hash. Mỗi lượt nhận có một liên kết riêng với thời điểm ghi nhận trong database. Truy vấn bằng tài khoản sở hữu schema.

```sql
SELECT r.source_type, r.source_id, r.id, r.first_seen_run_id,
       i.run_id, i.observed_at, p.status, q.error_code
FROM raw.invalid_observations i
JOIN raw.records r ON r.id = i.record_id
JOIN ops.pipeline_runs p ON p.run_id = i.run_id
LEFT JOIN ops.quarantine q ON q.run_id = i.run_id
ORDER BY r.id, i.run_id;
```

## Thử nâng cấp và phục hồi

1. Dừng đồng bộ, giữ bản nguồn tương ứng checkpoint, dùng `pg_dump -Fc` tạo bản sao lưu. Dùng `createdb` tạo database thử trống rồi chạy `pg_restore --exit-on-error -d <db_thu> <tep_dump>` với các role tương ứng. Xác minh đích bằng `SELECT current_database();`. Chỉ thực hiện các bước thử dưới đây trên bản sao.
2. Từ thư mục gốc, mở `psql -X -v ON_ERROR_STOP=1 -d <db_thu>` bằng tài khoản sở hữu bảng. Ghi lại kết quả đối chiếu dưới đây trước khi thử, sau mỗi lần nâng cấp và sau phục hồi.

```sql
SELECT (SELECT count(*) FROM raw.records) AS raw_rows,
       (SELECT count(*) FROM stg.orders) AS orders,
       (SELECT count(*) FROM stg.order_items) AS items,
       (SELECT count(*) FROM stg.refunds) AS refunds,
       (SELECT sum(event_net_sales_cents) FROM mart.daily_sales) AS net_cents,
       c.source_name, c.run_id, c.last_successful_upper
FROM (SELECT 1) seed LEFT JOIN ops.checkpoints c ON true;
```

3. Chạy khối sau trong `psql` trên bản sao trước mốc 8. Sau `ROLLBACK`, `SELECT to_regclass('raw.accepted_versions');` phải trả về NULL. Tiếp theo chạy lại khối hai lần với `COMMIT` thay cho `ROLLBACK`. Hai lần phải trả cùng số dòng, chỉ có một bản ghi phiên bản 4, các số đối chiếu ở bước 2 giữ nguyên.

```sql
BEGIN;
SELECT pg_advisory_xact_lock(724001);
\i sql/004_accepted_history.sql
SELECT (SELECT count(*) FROM raw.schema_migrations WHERE version = 4) AS applied,
       (SELECT count(*) FROM raw.accepted_versions) AS versions,
       (SELECT count(*) FROM raw.item_owners) AS owners,
       (SELECT count(*) FROM raw.unverified_legacy) AS unverified;
ROLLBACK;
```

4. Kiểm tra `check --sql-only` trên bản sao đã nâng cấp. Nếu cần quay lại sau khi commit, giữ các tiến trình ghi ở trạng thái dừng, khôi phục dump vào một database riêng và đối chiếu trước khi chuyển kết nối về phiên bản cũ. Nếu đã có lượt mới, giữ cả database mới và nguồn để đối soát, phát lại phần phát sinh sau bản sao lưu. Tránh chạy pipeline cũ trên schema mới vì nó sẽ bỏ qua lịch sử công bố.

### Phạm vi dữ liệu cũ

Migration lấy `published_run_id` và hash từ staging hiện hành. Với dòng hàng còn tồn tại, lượt công bố hiện hành là bằng chứng sớm nhất mà migration có thể xác nhận. Các dòng đã biến mất trước khi nâng cấp có thể thiếu thông tin chủ. Truy vấn sau liệt kê các bản raw chưa chứng minh được tại thời điểm chuyển đổi.

```sql
SELECT r.id, r.source_type, r.source_id, r.source_updated_at,
       r.payload_hash, r.first_seen_run_id
FROM raw.unverified_legacy u JOIN raw.records r ON r.id = u.record_id
ORDER BY r.source_type, r.source_id, r.id;
```

Danh sách được chốt khi nâng cấp. Thời gian thay thế mà mã cũ từng ghi cho payload lỗi vẫn được giữ nguyên. Muốn bổ sung các phiên bản và chủ cũ, cần snapshot đã xác nhận của từng lần công bố liên quan. Chỉ dựa vào trạng thái thành công của lượt thấy đầu có thể nhận nhầm cả khoản hoàn đang chờ.

## Kết quả thử trên PostgreSQL 17

Trên bản sao dữ liệu demo của `1d0b16b`, sau thử hoàn tác, áp dụng hai lần và phục hồi dump vào database riêng, cả ba đường kiểm tra đều giữ 10.908 bản raw, 10.000 đơn, 16.841 dòng, 908 khoản hoàn, 86.250.150 cent và checkpoint lượt 3 cùng mốc thời gian. Cả hai lần áp dụng đều có 10.908 phiên bản, 16.841 chủ và 0 bản chưa xác minh. Cả 14 kiểm tra SQL trên bản sao đã nâng cấp đều đạt. [Kiểm thử tích hợp](../tests/test_integration_db.py) còn mô phỏng một bản cũ chưa xác minh và một bản được công bố sau lần đầu thất bại.

### Đo thời gian đồng bộ ngày 14/12/2026

Chạy [cùng kịch bản](BENCHMARK.md#reproduce-the-experiment) với seed 20261213, trên cùng dịch vụ PostgreSQL 17 và mock API đã sẵn sàng. Mỗi lượt thử dùng một database mới. So sánh [9 lần đồng bộ trên main](benchmarks/m8-before.csv) ở `1d0b16b` với [9 lần trên mốc 8](benchmarks/m8-after.csv) ở `e590d84`. Bảng ghi trung vị và khoảng nhỏ nhất đến lớn nhất của ba lần thử, tính bằng giây.

| Bước | Pipeline trước | Pipeline sau | Gồm Compose trước | Gồm Compose sau |
|---|---:|---:|---:|---:|
| Nạp đủ | 12,360 (11,039–12,393) | 12,267 (12,133–12,710) | 14,704 (13,381–14,726) | 14,854 (14,515–14,939) |
| Chạy lại | 0,821 (0,787–0,842) | 0,832 (0,782–1,372) | 3,177 (2,952–3,322) | 3,405 (3,140–5,146) |
| Thêm 5 khoản hoàn | 0,937 (0,832–1,205) | 0,858 (0,798–0,889) | 3,392 (3,340–3,636) | 3,021 (2,946–3,282) |

Cả 18 lượt đều qua `check --acceptance`. Khi chạy lại, số bản raw mới bằng 0 và doanh số giữ nguyên 86.270.000 cent. Năm khoản hoàn muộn giảm doanh số còn 86.250.150 cent.

Tra lịch sử dùng tối đa ba truy vấn theo lô cho đơn, khoản hoàn và chủ dòng hàng. Ghi lịch sử dùng tối đa ba lệnh `INSERT ... SELECT`. Thời gian trung vị bên trong pipeline khi chạy lại tăng 11 ms, với một lượt lên tới 1,372 giây. Ba mẫu mỗi bước chưa đủ để kết luận về xu hướng hiệu năng. Hai bước tăng dần chỉ đọc lại CSV vì không có đơn trong cửa sổ 48 giờ.
