<#
.SYNOPSIS
    Native Windows installer for TaxPilot (Python 3.11+, .venv, Tesseract check, migrations, demo seed).
#>
$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

Write-Host "[1/6] Checking Python 3.11+..."
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Write-Error "Python was not found on PATH. Install Python 3.11+ from https://www.python.org/downloads/windows/ and retry."
    exit 1
}

$pyVersion = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}'); sys.exit(0 if sys.version_info >= (3, 11) else 1)"
if ($LASTEXITCODE -ne 0) {
    Write-Error "Python 3.11+ is required (found $pyVersion). Install Python 3.11+ and retry."
    exit 1
}
Write-Host "      Found Python $pyVersion"

Write-Host "[2/6] Creating .venv and installing requirements..."
if (-not (Test-Path ".venv\Scripts\python.exe")) {
    & python -m venv .venv
    if ($LASTEXITCODE -ne 0) { exit 1 }
}

$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
& $VenvPy -m pip install --upgrade pip --quiet
& $VenvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { exit 1 }

Write-Host "[3/6] Checking Tesseract OCR..."
$tesseractPath = $null
$tessCmd = Get-Command tesseract -ErrorAction SilentlyContinue
if ($tessCmd) {
    $tesseractPath = $tessCmd.Source
} else {
    $candidates = @(
        "C:\Program Files\Tesseract-OCR\tesseract.exe",
        "C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"
    )
    foreach ($cand in $candidates) {
        if (Test-Path $cand) {
            $tesseractPath = $cand
            break
        }
    }
}

if (-not $tesseractPath) {
    Write-Host ""
    Write-Host "ERROR: Tesseract OCR is not installed or not found." -ForegroundColor Red
    Write-Host "Install Tesseract on Windows using one of:"
    Write-Host "  1) winget install UB-Mannheim.TesseractOCR"
    Write-Host "  2) Download installer from https://github.com/UB-Mannheim/tesseract/wiki"
    Write-Host "Then re-run scripts\install.ps1."
    exit 1
}
Write-Host "      Found Tesseract at $tesseractPath"

Write-Host "[4/6] Configuring .env..."
if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
}
$envLines = Get-Content ".env"
$updatedTess = $false
$newLines = foreach ($line in $envLines) {
    if ($line -match "^TESSERACT_CMD=") {
        $updatedTess = $true
        "TESSERACT_CMD=$tesseractPath"
    } else {
        $line
    }
}
if (-not $updatedTess) {
    $newLines += "TESSERACT_CMD=$tesseractPath"
}
Set-Content -Path ".env" -Value $newLines -Encoding UTF8

Write-Host "[5/6] Running database migrations and demo setup..."
& $VenvPy -m app.cli migrate
if ($LASTEXITCODE -ne 0) { exit 1 }

$demoMode = & $VenvPy -c "from app.config import get_settings; print('true' if get_settings().DEMO_MODE else 'false')"
if ($demoMode.Trim() -eq "true") {
    & $VenvPy -m app.cli seed
    if ($LASTEXITCODE -ne 0) { exit 1 }
    & $VenvPy -m app.cli import-samples
    if ($LASTEXITCODE -ne 0) { exit 1 }
}

Write-Host "[6/6] Running installation health check..."
& $VenvPy -m app.cli check
if ($LASTEXITCODE -ne 0) { exit 1 }

Write-Host ""
Write-Host "Install complete. Start TaxPilot with: .\scripts\run.ps1" -ForegroundColor Green
