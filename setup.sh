#!/usr/bin/env bash
# OCI Catcher Pro v2 - Interactive Step-by-Step Setup Script (Linux / macOS)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SUDO=""
if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
    SUDO="sudo"
fi

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    echo "[SETUP] Dang khoi tao moi truong Python (.venv)..."
    if ! python3 -m venv "$APP_DIR/.venv" 2>/dev/null; then
        if command -v apt-get >/dev/null 2>&1; then
            echo "[SETUP] Cai dat python3-venv..."
            $SUDO apt-get update -y && $SUDO apt-get install -y python3-venv python3-pip
            python3 -m venv "$APP_DIR/.venv"
        else
            echo "[ERROR] Khong the tao Python venv. Hay cai dat python3-venv truoc." >&2
            exit 1
        fi
    fi
    "$APP_DIR/.venv/bin/pip" install --upgrade pip -q
    "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" -q
fi

exec "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" setup "$@"
