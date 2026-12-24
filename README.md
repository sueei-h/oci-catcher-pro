# 🛰️ OCI Catcher Pro — Tool Săn VPS Oracle Cloud Thế Hệ Mới

**OCI Catcher Pro** được thiết kế từ việc chắt lọc tinh hoa và khắc phục triệt để mọi nhược điểm của 3 dự án mã nguồn mở (`oci-arm-catcher` Rust, `oci-arm-catcher-turbo` Bash, và `Oracle_Cloud_Out_Of_Capacity_Script` Python):

* **Zero-OCID Auto-Discovery:** Không cần mò mẫm copy từng mã `SUBNET_ID`, `IMAGE_ID`, `AVAILABILITY_DOMAINS` trên web Oracle. Chỉ cần có API Key (`~/.oci/config`), tool tự động kiểm tra đúng **Home Region**, lấy toàn bộ AD, lọc đúng **Public Subnet** và chọn bản **Ubuntu / Oracle Linux (ARM hoặc AMD)** mới nhất.
* **3 Lớp Khóa Chống Đẻ Trùng Máy & Chống Trừ Tiền (`Zero-Bill Quota Guard`):**
  1. **Pre-flight Quota Guard:** Kiểm tra trước dung lượng Boot + Block Volume (trần **200 GB**), số OCPU/RAM đang chạy (hỗ trợ cả chuẩn mới **2 OCPU / 12 GB** sau 06/2026 lẫn khóa trần an toàn **4 OCPU / 24 GB** cho tài khoản **PAYG / Free cũ**), chặn tạo nhầm ngoài Home Region và chặn trùng `DISPLAY_NAME`.
  2. **Idempotent `opc-retry-token`:** Giữ nguyên token + AD khi rớt mạng/timeout giữa chừng, đảm bảo nếu gói tin trước đã lọt tới Oracle thì lần gửi lại chỉ nhận về máy cũ chứ tuyệt đối không tạo máy thứ 2.
  3. **Persistent `.caught.lock` + Exit Code Chuẩn Systemd/Docker:** Ghi file khóa ngay giây phút tạo thành công và sử dụng `RestartPreventExitStatus=2 78` để Systemd/Docker không bao giờ bị lặp vô tận khi săn xong hoặc khi sai cấu hình.
* **Thuật toán Hybrid Random Jitter + Exponential 429 Backoff:** Tắt hoàn toàn retry ngầm của OCI SDK (`NoneRetryStrategy`), chủ động ngủ ngẫu nhiên `[RETRY_MIN, RETRY_MAX]`, xoay vòng qua mọi AD + **Fallback Shapes** (ví dụ ưu tiên `4/24`, hết vòng tự thử `2/12`), và tự động giãn nhịp cấp số nhân khi gặp `HTTP 429` để bảo vệ tài khoản không bị Oracle khóa.
* **Đa Tài Khoản & Đa Kiến Trúc:** Treo cùng lúc nhiều tài khoản OCI, săn cả **Ampere ARM (`VM.Standard.A1.Flex`)** và **AMD (`VM.Standard.E2.1.Micro`)**, hỗ trợ cả khôi phục từ **Boot Volume cũ** và bơm kịch bản **`cloud-init`**.
* **Telegram Bot 2 Chiều & Live Dashboard Không Spam:**
  * Ghim **1 bảng Live Dashboard duy nhất** tự cập nhật êm ái (không rung chuông suốt nhiều ngày treo VPS).
  * **Nổ chuông báo tin ngay lập tức** kèm **Public IP**, lệnh `ssh` copy-paste và link Console khi săn dính máy hoặc khi gặp lỗi nghiêm trọng.
  * **Điều khiển trực tiếp từ điện thoại:** `/status`, `/pause`, `/resume`, `/interval 45 90`, `/shape 2 12`, `/log`.

---

## 🚀 Hướng Dẫn Triển Khai Nhanh Trên VPS Linux

### Bước 1: Chuẩn bị khóa API Oracle (`~/.oci/config`) & SSH Key trên VPS
1. Tạo cặp khóa SSH dùng để đăng nhập vào máy OCI sắp săn (nếu chưa có):
   ```bash
   ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519
   ```
2. Vào **Oracle Cloud Console** -> Góc phải trên **Profile** -> **My profile** -> **API keys** -> **Add API key** -> **Generate API key pair**:
   * Tải **Private Key (`.pem`)** về lưu tại `~/.oci/oci_api_key.pem` trên VPS (`chmod 600 ~/.oci/oci_api_key.pem`).
   * Copy đoạn **Configuration file preview** dán vào `~/.oci/config` trên VPS (sửa dòng `key_file=~/.oci/oci_api_key.pem`).

---

### Bước 2: Cài đặt & Cấu hình Tool

#### Cách 1: Chạy trực tiếp với Python + Systemd (Khuyên dùng, cực nhẹ RAM)
```bash
cd oci-catcher-pro
chmod +x install_vps.sh
./install_vps.sh
```
* **Nếu săn 1 tài khoản:** Mở file `.env` vừa tạo (`nano .env`), điền `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, chọn `ACCOUNT_TIER` (`free_new` cho acc mới 2 OCPU/12GB, hoặc `payg_free_guard` cho acc PAYG/acc cũ 4 OCPU/24GB). Các mục `SUBNET_ID`, `IMAGE_ID`, `AVAILABILITY_DOMAINS` có thể **bỏ trống** cho tool tự dò!
* **Nếu săn nhiều tài khoản cùng lúc:** Copy `cp config.example.yaml config.yaml` rồi khai báo danh sách các `profiles:` trong `config.yaml` (khi có `config.yaml`, tool sẽ tự ưu tiên đọc file này).

#### Kiểm tra thử (Read-only, không tạo máy) trước khi treo 24/7:
```bash
./.venv/bin/python main.py check
```
*(Tool sẽ in chi tiết tên Tenancy, Home Region, số OCPU/RAM và số GB ổ cứng đang dùng trên tổng 200 GB Free, cùng Subnet & Image tự tìm được).*

*(Tùy chọn)* Nếu muốn xuất toàn bộ OCID cụ thể ra file `.env`:
```bash
./.venv/bin/python main.py discover > .env
```

#### Bật chạy ngầm 24/7 bằng Systemd:
```bash
sudo systemctl enable --now oci-catcher-pro
sudo systemctl status oci-catcher-pro
tail -f logs/oci-catcher.log
```

---

#### Cách 2: Chạy bằng Docker Compose
```bash
cp .env.example .env
nano .env   # Điền TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, ACCOUNT_TIER...

# Kiểm tra cấu hình trước khi treo:
docker compose run --rm oci-catcher-pro check

# Treo ngầm 24/7:
docker compose up -d
docker compose logs -f
```

---

## 📱 Các Lệnh Điều Khiển Qua Telegram Bot

Chỉ tài khoản Telegram khớp với `TELEGRAM_CHAT_ID` của bạn mới có quyền điều khiển bot:

| Lệnh Telegram | Tác dụng |
| :--- | :--- |
| `/status` | Xem ngay bảng Live Dashboard (số lần thử, thống kê lỗi, nhịp chờ hiện tại) |
| `/pause` hoặc `/pause <tên_profile>` | Tạm dừng săn ngay lập tức |
| `/resume` hoặc `/resume <tên_profile>` | Tiếp tục săn ngay lập tức (đánh thức vòng ngủ hiện tại) |
| `/interval 45 90` | Đổi nóng khoảng thời gian Random Jitter sang `45s – 90s` |
| `/shape 1 6` hoặc `/shape 2 12` | Đổi nóng số OCPU & GB RAM đang săn (có kiểm tra Quota Guard chống vượt trần!) |
| `/log 20` | Đọc 20 dòng nhật ký mới nhất từ VPS ngay trên điện thoại |
| `/help` | Hiển thị bảng trợ giúp nhanh |

---

## 🔓 Mở Khóa Khi Muốn Săn Thêm Máy Khác
Sau khi săn thành công 1 máy, tool tự động khóa bằng file `state/<profile>__<display_name>.caught.lock` để bảo vệ tuyệt đối không tạo máy thứ 2. Khi bạn muốn săn thêm máy mới:
1. Đổi `DISPLAY_NAME` sang tên máy mới (hoặc chạy lệnh mở khóa):
   ```bash
   ./.venv/bin/python main.py unlock
   ```
2. Chạy `check` để đảm bảo Quota miễn phí vẫn còn trống, sau đó khởi động lại service.
