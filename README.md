# OCI Catcher Pro v2.0

Cong cu san instance Oracle Cloud (`VM.Standard.A1.Flex` & `VM.Standard.E2.1.Micro`) phien ban v2.0 duoc thiet ke lai toan dien de toi da hoa ty le bat trung slot, chong phat sinh phi va quan ly tinh gon qua Telegram Bot.

## Co che cot loi (Nang cap v2.0)

1. **Full AD Sweep + Rotating Start AD**: Quet toan bo Availability Domains trong cung mot chu ky (cach nhau `1.5s`) thay vi ngu 60-120s sau tung AD, dong thoi dao thu tu AD dau tien moi vong de moi AD deu co co hoi uu tien ngang nhau.
2. **Adaptive AIMD Rate Controller (`AdaptivePacer`)**:
   - Tat toan bo retry ngam cua OCI SDK (`NoneRetryStrategy`) de kiem soat chinh xac nhip goi API.
   - Tu dong tang toc dan ve nguong `RETRY_MIN` khi khong bi gioi han toc do, va tu dong gian nhip muot theo `Retry-After` khi gap `HTTP 429` (khong bi dong bang 5-10 phut khi chi gap 1 loi 429 ngan).
   - 4 che do toc do tich hop san: `turbo` (5-12s), `adaptive` (12-35s, mac dinh), `balanced` (25-50s), `safe` (60-120s).
3. **Fallback Shape Cascade & Hybrid Fault Domain**:
   - Khi cau hinh chinh (vd `4 OCPU / 24 GB`) het slot, tu dong thu tiep cau hinh du phong (`2:12`, `1:6`) ngay trong chu ky.
   - Ho tro `FAULT_DOMAIN_MODE=hybrid` xen ke auto-placement voi `FAULT-DOMAIN-1..3` de vuot cache dinh tuyen host pool.
4. **3 Lop An Toan + Live Instance Reconciliation**:
   - **Quota Guard**: Kiem tra Home Region, tong dung luong Boot + Block Volume tren toan Tenancy (`<= 200 GB`), so OCPU/RAM dang chay (`free_new` 2C/12G hoac `payg_free_guard` 4C/24G) va trung `DISPLAY_NAME`.
   - **Idempotent `opc-retry-token`**: Giu nguyen AD, Shape, Fault Domain va token khi rot mang/timeout de khong bao gio tao trung may thu 2.
   - **Live Reconciliation**: Khi gap `LimitExceeded` hoac dinh ky moi 25 vong, tu dong kiem tra tren OCI xem may `DISPLAY_NAME` da duoc tao ngam trong luc rot goi tin truoc do hay chua; neu co se tu dong thu hoi IP, ghi `.caught.lock` va bao thanh cong.
   - **Resilient Pre-flight**: Tu dong thu lai khi VPS khoi dong gap loi mang/5xx tam thoi thay vi dung han.
5. **Telegram Bot Quan Ly 2 Chieu Tinh Gon (Khong Icon)**:
   - Giao dien toi gian, khong icon/emoji, chi hien thi cac thong so van hanh thiet yeu.
   - Bang trang thai cap nhat tai cho kem nut bam van ban (`Refresh`, `Try Now`, `Pause`, `Resume`, `Turbo`, `Adaptive`, `Balanced`, `Safe`, `Quota`, `Instances`, `Logs`, `Help`).
   - Giu ket noi dieu khien (`KEEP_BOT_ALIVE=true`) ngay ca sau khi san xong hoac khi worker dung, cho phep doi ten may (`/name`), mo khoa (`/unlock`), doi cau hinh (`/shape`) va chay tiep (`/resume`) ngay tren dien thoai ma khong can SSH.

---

## Cai dat va Thiet lap tu dong tung buoc

### Tren VPS Linux
```bash
git clone https://github.com/sueei-h/oci-catcher-pro.git
cd oci-catcher-pro
./install_vps.sh
```

### Tren Windows
Chay truc tiep file `setup.bat` (hoac `.\setup.ps1` trong PowerShell) de nhap thong tin tung buoc, sau do chay `run.bat`.

Trinh cai dat tu dong (`setup`) se huong dan lan luot:
1. Nhap `TELEGRAM_BOT_TOKEN`, tu dong xac thuc Bot va tu dong lay `TELEGRAM_CHAT_ID` khi ban gui `/start` cho Bot.
2. Chon 1 tai khoan (`.env`), da tai khoan (`config.yaml`), hoac them tai khoan moi vao cau hinh san co.
3. Ket noi OCI bang `~/.oci/config`, dan truc tiep doan `Configuration file preview` + noi dung `.pem`, hoac nhap tung truong.
4. Ket noi truc tiep OCI ngay trong luc cai dat de kiem tra Home Region, hien thi Quota con trong, liet ke Public Subnet / Boot Volume / OS Image va goi y OCPU/RAM phu hop.

---

## Cac lenh CLI

```bash
python main.py setup                  # Trinh nhap thong tin tung buoc
python main.py check                  # Kiem tra API Key, Home Region va Quota (Read-only)
python main.py instances              # Xem danh sach VPS va Public IP dang chay tren OCI
python main.py run                    # Bat dau san
python main.py run --exit-on-complete # Tu thoat ngay sau khi tat ca profile hoan tat
python main.py unlock                 # Xoa file khoa .caught.lock
python main.py discover               # In mau .env tu dong do tim tu OCI
```

---

## Cac lenh Telegram Bot

| Lenh | Chuc nang |
| :--- | :--- |
| `/status` | Hien thi bang trang thai va cac nut dieu khien |
| `/now [profile]` | Thuc hien thu san ngay lap tuc |
| `/pause [profile]` | Tam dung san |
| `/resume [profile]` | Tiep tuc hoac khoi dong lai worker |
| `/mode <turbo\|adaptive\|balanced\|safe> [profile]` | Chuyen che do toc do san |
| `/interval <min> <max> [profile]` | Dat khoang thoi gian cho tuy chinh (giay) |
| `/shape <ocpu> <ram_gb> [fallback] [profile]` | Doi OCPU/RAM va fallback (vd: `/shape 4 24 2:12`) |
| `/name <ten_may_moi> [profile]` | Doi `DISPLAY_NAME` de san them may moi |
| `/tier <free_new\|payg_free_guard\|unlimited> [profile]` | Doi che do Quota Guard |
| `/unlock [profile]` | Xoa khoa `.caught.lock` |
| `/quota [profile]` | Xem han muc OCPU, RAM, Storage Free Tier truc tiep tu OCI |
| `/instances [profile]` | Xem danh sach VPS va Public IP tren OCI |
| `/log [so_dong]` | Xem log gan nhat |
| `/tz [vn\|sg\|utc\|+7\|Asia/Ho_Chi_Minh]` | Xem hoac doi nong mui gio hien thi dong ho (tu luu vao cau hinh) |
| `/stopbot` | Tat hoan toan tien trinh tu xa |
