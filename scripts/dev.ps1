$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Push-Location $RepoRoot

try {
    $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

    if (-not (Test-Path $VenvPython)) {
        Write-Host "Creating virtual environment in .venv..."
        python -m venv .venv
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    }

    Write-Host "Installing Python dependencies..."
    & $VenvPython -m pip install -r requirements.txt -r requirements-dev.txt
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "Running database migrations (alembic upgrade head)..."
    & $VenvPython -m alembic upgrade head
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "Starting TaxPilot development server..."
    & $VenvPython -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
}
finally {
    Pop-Location
}
