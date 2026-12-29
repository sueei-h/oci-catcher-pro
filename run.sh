#!/usr/bin/env bash
# OCI Catcher Pro v2 - Automated Runner & Background Daemon Script (Linux / macOS)
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PID_FILE="$APP_DIR/state/catcher.pid"
LOG_FILE="$APP_DIR/logs/oci-catcher.log"

if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
    "$APP_DIR/setup.sh"
    exit $?
fi

CMD="${1:-}"

is_running() {
    if [[ -f "$PID_FILE" ]]; then
        local pid
        pid="$(cat "$PID_FILE" 2>/dev/null || true)"
        if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
            return 0
        fi
    fi
    return 1
}

case "$CMD" in
    bg|daemon|start)
        if is_running; then
            echo "[INFO] OCI Catcher Pro dang chay ngam (PID $(cat "$PID_FILE"))."
            exit 0
        fi
        mkdir -p "$APP_DIR/state" "$APP_DIR/logs"
        nohup "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" run >/dev/null 2>>"$APP_DIR/logs/daemon.err" </dev/null &
        echo $! > "$PID_FILE"
        echo "[OK] Da bat chay ngam 24/7 (PID $(cat "$PID_FILE")). Dong SSH khong bi tat."
        echo "     Xem log: ./run.sh logs  |  Dung: ./run.sh stop  |  Trang thai: ./run.sh status"
        exit 0
        ;;
    stop)
        if is_running; then
            kill "$(cat "$PID_FILE")" 2>/dev/null || true
            rm -f "$PID_FILE"
            echo "[OK] Da dung tien trinh chay ngam."
        else
            rm -f "$PID_FILE"
            echo "[INFO] Khong co tien trinh chay ngam nao."
        fi
        exit 0
        ;;
    restart)
        "$0" stop >/dev/null 2>&1 || true
        sleep 1
        exec "$0" bg
        ;;
    status)
        if is_running; then
            echo "[RUNNING] OCI Catcher Pro dang chay ngam (PID $(cat "$PID_FILE"))."
        else
            echo "[STOPPED] OCI Catcher Pro hien khong chay ngam."
        fi
        exit 0
        ;;
    logs|log)
        mkdir -p "$APP_DIR/logs"
        touch "$LOG_FILE"
        exec tail -n 30 -f "$LOG_FILE"
        ;;
esac

if [[ ! -f "$APP_DIR/.env" && ! -f "$APP_DIR/config.yaml" && ! -f "$APP_DIR/config.yml" ]]; then
    echo "[INFO] Chua co file cau hinh (.env / config.yaml). Dang mo trinh cai dat..."
    "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" setup
    exit $?
fi

exec "$APP_DIR/.venv/bin/python" "$APP_DIR/main.py" "$@"
