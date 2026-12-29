@echo off
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" main.py setup %*
    exit /b %ERRORLEVEL%
)

python -c "import oci, yaml, dotenv, requests" >nul 2>&1
if %ERRORLEVEL% EQU 0 (
    python main.py setup %*
    exit /b %ERRORLEVEL%
)

echo [SETUP] Dang khoi tao moi truong Python (.venv)...
python -m venv .venv
if %ERRORLEVEL% NEQ 0 (
    echo [ERROR] Khong tim thay Python. Vui long cai dat Python 3.10+ truoc.
    pause
    exit /b 1
)
".venv\Scripts\pip.exe" install --upgrade pip -q
".venv\Scripts\pip.exe" install -r requirements.txt -q
".venv\Scripts\python.exe" main.py setup %*
