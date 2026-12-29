@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD=python"
if exist ".venv\Scripts\python.exe" (
    set "PY_CMD=.venv\Scripts\python.exe"
) else (
    python -c "import oci, yaml, dotenv, requests" >nul 2>&1
    if %ERRORLEVEL% NEQ 0 (
        call setup.bat
        exit /b %ERRORLEVEL%
    )
)

if not exist ".env" if not exist "config.yaml" if not exist "config.yml" (
    echo [INFO] Chua co cau hinh. Dang mo trinh nhap thong tin tung buoc...
    "%PY_CMD%" main.py setup
    exit /b %ERRORLEVEL%
)

"%PY_CMD%" main.py %*
