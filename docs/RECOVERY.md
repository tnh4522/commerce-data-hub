# Diễn tập khôi phục PostgreSQL và Metabase

Từ checkout sạch, chạy bằng PowerShell 7 với Docker Compose hỗ trợ `!reset` và `!override`. Cần đủ chỗ cho hai bộ volume và hai bản dump. Bài này chạy theo yêu cầu, ngoài hai job CI.

```powershell
git rev-parse HEAD
git status --porcelain
pwsh -NoProfile -File ./scripts/demo.ps1 -Recovery
```

Lưu SHA, kết quả đối chiếu và thời gian in ra. Lệnh trả mã khác 0 khi một bước lỗi. [Demo](../scripts/demo.ps1) dùng tên dự án ngẫu nhiên, cấu hình từ `.env.example`, tài khoản Metabase tạm và dữ liệu giả lập. [Bước phục hồi](../scripts/recovery.ps1) chỉ nhận dự án tạm do demo tạo. Không dùng script để sao lưu hệ thống đang phục vụ người dùng. Bản sao và mật khẩu tạm sẽ bị hủy khi kết thúc.

## Điểm chốt và bản sao

1. Chạy [bộ kiểm tra API](METABASE_HANDOFF.md) với fixture ba đơn và nguồn 10.000 đơn. Xác nhận lượt 2 có `new_raw=0`, lượt 3 công bố năm khoản hoàn muộn, lượt 4 bị từ chối và lượt 5 phục hồi. Khởi động lại cùng volume, xác minh dashboard và ghi lần đối soát cuối.
2. Chờ mọi lệnh ghi kết thúc. Dừng Metabase và mock API, giữ hai máy chủ PostgreSQL trên mạng nội bộ. Ghi toàn bộ hàng checkpoint, số dòng raw, quarantine, đối soát, tổng cent theo ngày sự kiện và SHA-256 của từng bảng lịch sử. Khi tính hash, sắp xếp `raw.accepted_versions` và `raw.item_owners` theo khóa chính rồi ghép các hàng JSON bằng LF.
3. Dùng `pg_dump -Fc` riêng cho `commerce` và `metabaseappdb`. Sao chép tệp nhị phân bằng Compose. Giữ cùng bộ `orders.json`, `refunds.csv`, `manifest.json` và `dashboard-ids.json`. Database fixture chỉ dùng để kiểm tra bộ lọc ban đầu, nằm ngoài phạm vi phục hồi của dashboard 10.000 đơn.
4. Giữ sáu checksum SHA-256 trong bộ nhớ. Cố ý cắt ngắn một bản phụ của `commerce.dump`. Bộ kiểm tra phải từ chối bản hỏng trước khi ghi vào đích. Kiểm lại từng tệp trong bộ nguyên vẹn trước khi tạo dịch vụ đích.

## Kiểm tra ở đích trước khi mở ghi

- Dự án mang hậu tố `restore` dùng mạng và volume mới, không mở cổng ra máy chủ. Gắn bản sao các tệp nguồn ở chế độ chỉ đọc. Khởi động hai dịch vụ PostgreSQL 17 trước. PostgreSQL khởi tạo hai chủ sở hữu `hub_admin`, `metabase` cùng `hub_reader` với mật khẩu khớp cấu hình kết nối đã lưu. Từ mốc 20 còn cần tạo nhóm `hub_checker NOLOGIN` trước khi phục hồi quyền. Bản dump từng DB không chứa các role cấp cluster.
- Chạy `pg_restore --exit-on-error --single-transaction` vào từng database trống. Giữ nguyên chủ sở hữu và quyền đọc. Đối chiếu toàn bộ kết quả SQL với điểm chốt. Chạy `check --acceptance --require-current --json` trên bộ nguồn đã khôi phục, kiểm tra mã thoát, mã công bố và số tiền. Không chạy `sync` hay `check --record`.
- Bật Metabase với DB ứng dụng vừa khôi phục. Dùng phiên API mới để đọc dashboard theo ID cũ, so sánh ID tab, thẻ và vị trí thẻ, truy vấn cả 14 thẻ với `ignore_cache=true` qua `hub_reader`. Kiểm tra ba báo cáo, 14 kết quả SQL, trạng thái snapshot và lịch sử lỗi. Không tạo lại tài khoản, kết nối, bộ sưu tập hay dashboard. So khớp kết quả SQL lần nữa sau khi đọc.

## Dừng và hoàn tác

Khi bất kỳ kiểm tra nào sai, giữ kết nối người dùng ở hệ thống gốc, cô lập đích và kiểm tra checksum, phiên bản, quyền, checkpoint và thông báo lỗi. Dùng bộ sao lưu còn nguyên để thử lại vào volume mới. Không provision để che lỗi mất ID. Trong demo, script dọn dự án đích kể cả khi kiểm tra lỗi, đối chiếu lại nguồn và DB nghiệp vụ gốc rồi mới dọn dự án demo. Không thay đổi kết nối người dùng.

Nếu script bị ngắt cưỡng bức, kiểm tra tên và thư mục tạm đã in ra bằng `docker compose ls -a`. Chỉ trong thư mục tạm của lần đó, kiểm tra từng dự án bằng `ps -a`. Dọn đích trước rồi làm theo [cách dọn demo](../README.md#demo-biệt-lập-trên-powershell-7) cho dự án gốc. Lệnh sau chỉ áp dụng khi đã có `restore.yml`. Thay tên mẫu bằng tên đích đã xác nhận và chỉ thay `ps -a` bằng `--profile tools down --volumes` khi đúng dự án.

```powershell
docker compose -p 'hubdemo…restore' -f docker-compose.yml -f scripts/benchmark.compose.yml -f demo.yml -f restore.yml ps -a
```

Với bản sao vận hành, lưu riêng checksum và thông tin khôi phục role, khóa mã hóa và cấu hình kết nối trong kho được bảo vệ. Giới hạn truy cập bản dump vì DB ứng dụng chứa thông tin kết nối. Không đưa dump, biến môi trường, token, bản ghi nguồn hoặc log đầy đủ lên GitHub.

## Mốc 20 ngày 15/12/2026

Đã chạy `scripts/demo.ps1 -Recovery` trên bản xuất sạch [9d8a561](https://github.com/tnh4522/commerce-data-hub/commit/9d8a5618a7dfa39098aef2953421ab1b989731d2) với PostgreSQL 17 và Metabase v0.65.9.4. Cùng mã nguồn được dùng cho [phép đo đồng bộ và đối soát](BENCHMARK.md). Thời điểm trong bảng dùng UTC.

| Bằng chứng | Kết quả |
|---|---|
| Lượt 1 và 2 | 86.270.000 cent, lượt 2 đọc 903 khoản hoàn, `new_raw=0` |
| Lượt 3 và 4 | 86.250.150 cent, lượt 4 bị từ chối với `VALIDATION_ERROR`, giữ lượt 3 tại `2026-12-15T09:00:14Z` |
| Lượt 5 sau phục hồi | `2026-12-15T09:00:36Z`, 10.909 raw, 1 cách ly, 6 lần kiểm đã ghi |
| 10.908 phiên bản được chấp nhận | `1efd39e0fa57bbae18ef6aa29be4ec288c957c5903d183e335ee350ddacbffa5` |
| 16.841 chủ dòng | `7c0d0b6a2a5f89516adfce135d3f428d3224d61734e1d90bb3e8614e27809998` |
| Dashboard 1 | 3 tab, 14 thẻ và vị trí thẻ giữ nguyên ID. Cả ba báo cáo chênh 0 cent. Lịch sử còn lượt 4, lượt 5 đạt 14/14 kiểm định. |

Sao lưu mất **2,072 giây**, phục hồi mất **76,068 giây** trong một lần thử trên máy đã có image. Bản phụ hỏng bị từ chối trước khi ghi. Dashboard được kiểm tra sau khi khởi động lại và trên DB phục hồi trước khi chạy lại provision. [Kiểm thử trực tiếp](../tests/reader_access.py) xác nhận tài khoản BI chỉ đọc được năm view, chạy được sáu truy vấn, không đọc được mã khách, raw, nội dung cách ly hoặc thông báo lỗi gốc và không ghi được dữ liệu. DB và tệp nguồn ban đầu vẫn khớp điểm chốt sau khi dọn đích.

## Mốc 15 ngày 15/12/2026

Đã chạy từ checkout sạch [4de155a](https://github.com/tnh4522/commerce-data-hub/commit/4de155aa799ba56bb0e06e191a0e22238ae762b9). Cùng mã này qua 35 unit test, 39 bài tích hợp gồm kiểm tra reset và [9 lượt benchmark](BENCHMARK.md). Bài Metabase chạy riêng với `-Recovery`. Lượt 4 giữ nguyên checkpoint của lượt 3 tại `2026-12-14T17:23:22Z`. Mốc thời gian trong bảng dùng UTC.

| Đối chiếu | Trước sao lưu và sau phục hồi |
|---|---|
| Công bố, biên trên loại trừ | Lượt 5, `2026-12-14T17:23:47Z` |
| Nguồn và staging | 10.000 đơn, 16.841 dòng hàng, 908 dòng hoàn |
| Raw, cách ly, lần đối soát đã ghi | 10.909, 1, 6 |
| 10.908 phiên bản đã chấp nhận | `24a93c03dfe88b1852fdfd5ec391c85ca30b3ca9f9c0f7fed5aa00763df57a18` |
| 16.841 chủ dòng | `7c0d0b6a2a5f89516adfce135d3f428d3224d61734e1d90bb3e8614e27809998` |
| Kiểm tra | `PASS` tại checkpoint, snapshot `CURRENT`, đủ 14/14 kiểm định |
| Dashboard 1 | Cùng ID 3 tab và 14 thẻ, 86.250.150 cent, cả ba báo cáo chênh 0 cent |

Bản phụ hỏng bị từ chối. Sau diễn tập, checkpoint, hash lịch sử, tổng tiền, số dòng và tệp nguồn gốc vẫn khớp. So sánh hash giữa hai bên trong cùng lần diễn tập vì thời điểm hoàn muộn thay đổi khi tạo lại dữ liệu.

Thời gian sao lưu **1,913 giây** tính từ lúc bắt đầu tạo bộ sao lưu sau khi dừng ghi. Thời gian phục hồi **72,758 giây** tính từ kiểm tra bộ sao lưu đến khi hoàn tất truy vấn API và đối chiếu cuối. Phép đo gồm tạo volume, khởi động PostgreSQL, nạp hai DB, kiểm tra nguồn và khởi động Metabase với image đã có trên máy. Thời gian tải image, lấy bản sao từ nơi lưu trữ ngoài và chuyển kết nối người dùng nằm ngoài phép đo.

Không mất bản ghi nào so với điểm chốt trong lần thử đã dừng ghi. Khi vận hành, mọi thay đổi sau bản sao nhất quán gần nhất đều có thể mất nếu không ghi nhật ký hoặc đọc bù. Chủ hệ thống cần quyết định thời gian gián đoạn tối đa (RTO) và khoảng dữ liệu chấp nhận mất (RPO) trước khi chọn lịch sao lưu và cơ chế phục hồi.
