#!/usr/bin/env bash
# OCI Catcher Pro v2 - One-Command VPS Installer & Interactive Setup (Linux)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CURRENT_USER="$(whoami)"
SUDO=""
if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
fi

echo "[1/3] Khoi tao moi truong Python tai: $APP_DIR"
if ! python3 -m venv "$APP_DIR/.venv" 2>/dev/null; then
    if command -v apt-get >/dev/null 2>&1; then
        $SUDO apt-get update -y && $SUDO apt-get install -y python3-venv python3-pip openssh-client
        python3 -m venv "$APP_DIR/.venv"
    else
        echo "[ERROR] Vui long cai dat python3-venv truoc khi chay." >&2
        exit 1
    fi
fi

"$APP_DIR/.venv/bin/pip" install --upgrade pip -q
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
chmod +x "$APP_DIR/setup.sh" "$APP_DIR/run.sh" 2>/dev/null || true

if command -v systemctl >/dev/null 2>&1 && [[ -d /etc/systemd/system ]] && systemctl list-units >/dev/null 2>&1; then
    echo "[2/3] Dang ky dich vu Systemd (oci-catcher-pro.service)"
    SERVICE_OUT="/tmp/oci-catcher-pro.service"
    sed -e "s|User=ubuntu|User=$CURRENT_USER|g" \
        -e "s|/opt/oci-catcher-pro|$APP_DIR|g" \
        "$APP_DIR/systemd/oci-catcher-pro.service" > "$SERVICE_OUT"
    $SUDO cp "$SERVICE_OUT" /etc/systemd/system/oci-catcher-pro.service
    $SUDO systemctl daemon-reload
    rm -f "$SERVICE_OUT"
else
    echo "[2/3] Moi truong Container VPS (khong dung systemd) -> Se dung che do Background Daemon (./run.sh bg)"
fi

if [[ -t 0 ]]; then
    echo "[3/3] Khoi dong trinh nhap cau hinh tung buoc..."
    exec "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" setup
fi

echo "[DONE] Cai dat hoan tat. Chay './setup.sh' de nhap thong tin va './run.sh bg' de chay ngam 24/7."
