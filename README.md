# YouTube Account Migrator

Bộ công cụ Python hỗ trợ chuyển **Kênh đã đăng ký**, **Danh sách phát** và **Lịch sử xem** từ dữ liệu **Google Takeout** của tài khoản Google cũ sang tài khoản Google mới.

---

## Tính năng chính

1. **`migrate_youtube.py` (qua YouTube Data API v3):**
   - Hỗ trợ cả cấu trúc thư mục Google Takeout tiếng Việt (`đăng ký`, `danh sách phát`) và tiếng Anh (`subscriptions`, `playlists`).
   - Tự động kiểm tra các kênh đã đăng ký sẵn trên tài khoản mới để tránh trùng lặp.
   - Lưu tiến độ vào `migration_state.json` — tự động chạy tiếp khi hết hạn mức API ngày (`10,000 units/ngày` ≈ 200 lượt thêm kênh/video) hoặc dùng nhiều Google Cloud Project song song qua `--client-secret` và `--token-file`.
2. **`migrate_history.py` (qua `yt-dlp`):**
   - Đọc `nhật ký xem.html` / `watch-history.json`, tự lọc quảng cáo, lọc video trùng và **đảo ngược thứ tự** (cũ → mới) để đánh dấu lại lên tài khoản mới.
   - Hỗ trợ đọc cookie trực tiếp từ trình duyệt (`--browser chrome`, `firefox`, `brave`...) hoặc từ file `--browser cookies.txt`.
   - Hỗ trợ chạy đa luồng (`--workers`), tùy chỉnh thời gian nghỉ (`--delay`), giới hạn số video gần nhất (`--limit`).
   - Tự động bỏ qua video đã xóa/riêng tư/không khả dụng, và **đối chiếu trực tiếp với `feed/history`** mỗi 50 video để phát hiện nếu YouTube âm thầm ngừng ghi nhận (không trừ oan tiến độ vào `history_state.json`).

---

## Yêu cầu hệ thống & Cài đặt

- Python **3.10+**
- Trên Linux (nếu đọc cookie trực tiếp từ Chrome/Chromium): cần gói `secretstorage` (đã có sẵn trong `requirements.txt`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

---

## Bước 1: Xuất và giải nén Google Takeout

1. Đăng nhập **tài khoản cũ** tại [Google Takeout](https://takeout.google.com/).
2. Bấm **Bỏ chọn tất cả**, chỉ tích chọn **YouTube và YouTube Music** → tạo bản xuất và tải về.
3. Giải nén thư mục `Takeout` (ví dụ vào `~/Downloads/Takeout_YouTube`).
   > **Mẹo:** Nếu file `.zip` quá nặng do chứa video đã đăng, bạn chỉ cần giải nén 3 phần: `đăng ký/` (`subscriptions/`), `danh sách phát/` (`playlists/`) và `lịch sử/nhật ký xem.html` (`history/watch-history.json`).

---

## Bước 2: Chuyển Kênh đăng ký & Danh sách phát (`migrate_youtube.py`)

### 2.1. Tạo `client_secret.json` trên Google Cloud Console

1. Truy cập [Google Cloud Console](https://console.cloud.google.com/) và tạo một Project mới.
2. Vào **APIs & Services > Library**, tìm **YouTube Data API v3** và bấm **Enable**.
3. Vào **APIs & Services > OAuth consent screen**:
   - Chọn **External**, điền tên app và email của bạn → Lưu.
   - Tại mục **Test users**: bấm **Add users** và **thêm `<EMAIL_MOI>`** (tài khoản nhận dữ liệu) → Lưu. *(Bắt buộc khi app đang ở chế độ Testing).*
4. Vào **APIs & Services > Credentials > + Create Credentials > OAuth client ID**:
   - Chọn loại **Desktop app**, tải file JSON về và đổi tên thành `client_secret.json` đặt vào thư mục project.

### 2.2. Chạy kiểm tra thử (`--dry-run`)

```bash
python3 migrate_youtube.py --takeout-dir ~/Downloads/Takeout_YouTube --dry-run
```

### 2.3. Chạy chuyển dữ liệu

```bash
python3 migrate_youtube.py --takeout-dir ~/Downloads/Takeout_YouTube
```

- Lần đầu chạy, trình duyệt sẽ mở ra — hãy **đăng nhập bằng `<EMAIL_MOI>`** và cấp quyền.
- **Tùy chọn hữu ích:**
  - `--skip-playlists`: Chỉ chuyển kênh đăng ký.
  - `--skip-subscriptions`: Chỉ chuyển danh sách phát.
  - **Chạy nhiều project để vượt hạn mức 200 lượt/ngày:** Tạo thêm project khác (`client_secret2.json`, `client_secret3.json`...) và truyền kèm `--token-file` riêng:
    ```bash
    python3 migrate_youtube.py \
      --takeout-dir ~/Downloads/Takeout_YouTube \
      --client-secret client_secret2.json \
      --token-file token2.json \
      --skip-playlists
    ```
- **Mẹo chuyển Playlist nhanh không tốn quota:** Với các danh sách phát có sẵn trên acc cũ (kể cả *Xem sau* hoặc *Video đã thích* sau khi gom vào playlist thường), bạn có thể bật **Cộng tác (Collaborate)** hoặc **Share link** rồi lưu sang acc mới.

---

## Bước 3: Chuyển Lịch sử xem (`migrate_history.py`)

> **Lưu ý:**
> - Trước khi chạy, hãy mở trình duyệt (ví dụ Chrome) và **đăng nhập sẵn `<EMAIL_MOI>`** trên YouTube.
> - Không giữ được ngày giờ xem cũ (YouTube sẽ ghi nhận theo ngày chạy, nhưng vẫn giữ thứ tự cũ → mới).
> - Nếu lịch sử có hàng chục nghìn video, nên dùng `--limit 20000` (20,000 video gần nhất là đủ để thuật toán đề xuất học lại chính xác).

### 3.1. Kiểm tra thử (`--dry-run`)

```bash
python3 migrate_history.py \
  --takeout-dir ~/Downloads/Takeout_YouTube \
  --limit 20000 \
  --dry-run
```

### 3.2. Chạy chuyển lịch sử xem

Cấu hình khuyên dùng (cân bằng giữa tốc độ và độ ổn định):

```bash
python3 migrate_history.py \
  --takeout-dir ~/Downloads/Takeout_YouTube \
  --browser chrome \
  --limit 20000 \
  --workers 1 \
  --delay 2.5
```

*(Nếu muốn chạy nhanh hơn có thể tăng `--workers 2 --delay 3.0`; nếu dùng file cookie xuất tay thay vì trình duyệt trực tiếp thì truyền `--browser cookies.txt`).*

### Các tham số của `migrate_history.py`

| Tham số | Mặc định | Ý nghĩa |
| :--- | :--- | :--- |
| `--takeout-dir` | *(Bắt buộc)* | Đường dẫn thư mục đã giải nén từ Google Takeout. |
| `--browser` | `chrome` | Tên trình duyệt (`chrome`, `firefox`, `brave`...) hoặc đường dẫn file `cookies.txt`. |
| `--limit` | `0` | Số video gần nhất cần chuyển (`0` = toàn bộ). |
| `--workers` | `1` | Số luồng chạy song song (khuyên dùng `1` hoặc `2`). |
| `--delay` | `1.5` | Thời gian nghỉ (giây) giữa mỗi video trên mỗi luồng. |
| `--state-file` | `history_state.json` | File lưu tiến độ để chạy tiếp khi tạm dừng. |
| `--dry-run` | `False` | Chỉ thống kê số video, không gửi lên YouTube. |

---

## Xử lý sự cố thường gặp

- **`[TẠM DỪNG] YouTube đang âm thầm bỏ qua không ghi nhận lịch sử`:** Tài khoản vừa gửi quá nhiều lượt xem liên tục nên YouTube tạm ngưng ghi nhận. Đợi 30–60 phút (hoặc vài tiếng) rồi chạy lại với `--workers 1 --delay 3.0`; các video chưa được ghi đã tự động được giữ lại để chạy bù.
- **`[DỪNG] Cookie hết hạn`:** Mở lại trình duyệt kiểm tra đã đăng nhập đúng `<EMAIL_MOI>` trên YouTube chưa (hoặc xuất lại `cookies.txt` mới).
- **`[TẠM DỪNG] Đã hết quota YouTube API trong ngày` (ở `migrate_youtube.py`):** Đợi sau 15:00 giờ Việt Nam (00:00 giờ Pacific) để Google reset quota, hoặc dùng thêm file `client_secret` từ project khác.
