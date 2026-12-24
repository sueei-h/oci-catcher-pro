#!/usr/bin/env bash
# ==============================================================================
# Cài đặt tự động OCI Catcher Pro trên VPS Linux (Ubuntu / Debian / Oracle Linux)
# ==============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CURRENT_USER="$(whoami)"

echo "🚀 Đang cài đặt môi trường Python virtualenv tại: $APP_DIR"
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q

if [[ ! -f "$APP_DIR/.env" && ! -f "$APP_DIR/config.yaml" ]]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "✅ Đã tạo file mẫu $APP_DIR/.env (Hãy chỉnh sửa thông tin Telegram & OCI trước khi chạy)."
fi

SERVICE_OUT="/tmp/oci-catcher-pro.service"
sed -e "s|User=ubuntu|User=$CURRENT_USER|g" \
    -e "s|/opt/oci-catcher-pro|$APP_DIR|g" \
    "$APP_DIR/systemd/oci-catcher-pro.service" > "$SERVICE_OUT"

if command -v systemctl >/dev/null 2>&1 && [[ -d /etc/systemd/system ]]; then
    echo "⚙️ Đang đăng ký dịch vụ Systemd (cần quyền sudo)..."
    sudo cp "$SERVICE_OUT" /etc/systemd/system/oci-catcher-pro.service
    sudo systemctl daemon-reload
    echo "✅ Hoàn tất! Các bước tiếp theo:"
    echo "  1. Kiểm tra kết nối & quota : $APP_DIR/.venv/bin/python $APP_DIR/main.py check"
    echo "  2. Bật chạy ngầm 24/7       : sudo systemctl enable --now oci-catcher-pro"
    echo "  3. Xem trạng thái dịch vụ   : sudo systemctl status oci-catcher-pro"
else
    echo "✅ Đã cài đặt xong virtualenv! Chạy lệnh kiểm tra:"
    echo "  $APP_DIR/.venv/bin/python $APP_DIR/main.py check"
fi
rm -f "$SERVICE_OUT"
