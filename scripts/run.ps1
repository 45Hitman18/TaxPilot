<#
.SYNOPSIS
    Start the TaxPilot web server using the local .venv.
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Error "Virtual environment not found at .venv. Run .\scripts\install.ps1 first."
    exit 1
}

& $VenvPy -m uvicorn app.main:app --host 127.0.0.1 --port 8000
