# Simple Downloader 2

Dán link, tải về bằng nhiều luồng song song: video mạng xã hội, trang web có video, và file bất kỳ.

- Chạy từ mã nguồn: `py -m pip install -r requirements.txt` rồi `py main.py`
- Đóng gói: `build.bat` → `dist\SimpleDownloader.exe`
- Kiểm thử (không cần mạng): `py -m unittest discover tests`

## Cách hoạt động

| File | Việc |
|---|---|
| `simpledl/engine.py` | Tải đa luồng, chia lại đoạn khi luồng rảnh, tải tiếp, tự lấy link mới khi hết hạn |
| `simpledl/extract.py` | Tìm link tải: file trực tiếp → yt-dlp → mã HTML → trình duyệt ẩn |
| `simpledl/browser.py` | Điều khiển Chrome/Edge có sẵn: đăng nhập và bắt link video |
| `simpledl/tools.py` | Tải và cập nhật yt-dlp, Deno, ffmpeg (có kiểm tra SHA-256) |
| `simpledl/jobs.py` | Hàng đợi, ghép hình/tiếng, MP3, phụ đề |
| `simpledl/gui.py` | Giao diện |

Dữ liệu nằm ở `%LOCALAPPDATA%\SimpleDownloader`. File `cookies.txt` trong đó là phiên đăng nhập
của bạn, không mã hoá: đừng gửi cho ai. Xoá bằng menu *Đăng nhập trang web → Xoá đăng nhập đã lưu*.

## Video chỉ có tiếng, không có hình

Bản nét nhất của nhiều trang dùng kiểu nén AV1/VP9 mà điện thoại, TV hay trình phát cũ không đọc được. Ô **Dễ xem (H.264)**
(bật sẵn) tự chuyển các video này sang H.264 sau khi tải, giữ nguyên độ phân giải. Bỏ chọn nếu muốn giữ file gốc và xong nhanh hơn.

## Khi một link không tải được

1. Bấm **Cập nhật bộ tải** (ứng dụng cũng tự kiểm tra mỗi ngày).
2. Nếu báo cần đăng nhập: **Đăng nhập trang web**, rồi **Thử lại**.
3. Nội dung có DRM (Netflix, Spotify...) không tải được.
