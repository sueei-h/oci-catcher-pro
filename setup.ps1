$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    & python -c "import oci, yaml, dotenv, requests" 2>$null
    if ($LASTEXITCODE -eq 0) {
        & python main.py setup @args
        exit $LASTEXITCODE
    }
    Write-Host "[SETUP] Dang khoi tao moi truong Python (.venv)..."
    & python -m venv .venv
    & ".\.venv\Scripts\pip.exe" install --upgrade pip -q
    & ".\.venv\Scripts\pip.exe" install -r requirements.txt -q
}

& $venvPy main.py setup @args
exit $LASTEXITCODE
