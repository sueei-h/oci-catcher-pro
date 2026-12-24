#!/usr/bin/env bash
# ==============================================================================
# Cài đặt & Cấu hình tương tác 1 lệnh cho OCI Catcher Pro trên VPS Linux
# (Không cần dùng nano sửa bất kỳ file nào!)
# ==============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CURRENT_USER="$(whoami)"

echo "🚀 Đang cài đặt môi trường Python virtualenv tại: $APP_DIR"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

SERVICE_OUT="/tmp/oci-catcher-pro.service"
sed -e "s|User=ubuntu|User=$CURRENT_USER|g" \
    -e "s|/opt/oci-catcher-pro|$APP_DIR|g" \
    "$APP_DIR/systemd/oci-catcher-pro.service" > "$SERVICE_OUT"

if command -v systemctl >/dev/null 2>&1 && [[ -d /etc/systemd/system ]]; then
    echo "⚙️ Đang đăng ký dịch vụ Systemd (cần quyền sudo)..."
    sudo cp "$SERVICE_OUT" /etc/systemd/system/oci-catcher-pro.service
    sudo systemctl daemon-reload
fi
rm -f "$SERVICE_OUT"

# Tự động mở Trình Cài Đặt Hỏi-Đáp Từng Bước nếu đang chạy trên terminal tương tác!
if [[ -t 0 ]]; then
    echo ""
    read -r -p "✨ Bạn có muốn mở Trình nhập Key & Cấu hình từng bước ngay bây giờ không (khỏi cần dùng nano)? [Y/n]: " ans
    ans="${ans:-Y}"
    if [[ "$ans" =~ ^[YyCc1] ]]; then
        exec "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" setup
    fi
fi

if [[ ! -f "$APP_DIR/.env" && ! -f "$APP_DIR/config.yaml" ]]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
fi

echo "✅ Đã cài đặt xong! Bất cứ lúc nào muốn cấu hình lại mà không cần nano, hãy chạy:"
echo "   ./setup.sh"
