#!/usr/bin/env bash
# ==============================================================================
# Trình thiết lập tương tác từng bước (Không cần mở nano sửa file!)
# ==============================================================================
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    echo "📦 Đang khởi tạo môi trường Python lần đầu..."
    python3 -m venv "$APP_DIR/.venv"
    "$APP_DIR/.venv/bin/pip" install --upgrade pip -q
    "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
fi

exec "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" setup
