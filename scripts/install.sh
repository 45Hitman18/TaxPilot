#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"

echo "[1/6] Checking Python 3.11+..."
PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    echo "ERROR: python3 not found. Install Python 3.11+ and retry." >&2
    exit 1
fi
"$PYTHON_BIN" -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" || {
    echo "ERROR: Python 3.11+ is required." >&2
    exit 1
}

echo "[2/6] Creating .venv and installing requirements..."
if [ ! -x ".venv/bin/python" ]; then
    "$PYTHON_BIN" -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip --quiet
.venv/bin/python -m pip install -r requirements.txt

echo "[3/6] Checking Tesseract OCR..."
if ! command -v tesseract >/dev/null 2>&1; then
    echo "ERROR: Tesseract OCR is not installed or not on PATH." >&2
    echo "Install on Ubuntu/Debian: sudo apt-get install -y tesseract-ocr tesseract-ocr-eng" >&2
    echo "Install on macOS:         brew install tesseract" >&2
    exit 1
fi

echo "[4/6] Configuring .env..."
if [ ! -f ".env" ]; then
    cp .env.example .env
fi

echo "[5/6] Running database migrations and demo setup..."
.venv/bin/python -m app.cli migrate
DEMO_VAL="${DEMO_MODE:-$(grep -E '^DEMO_MODE=' .env | head -n1 | cut -d= -f2 || true)}"
if [ "$DEMO_VAL" = "true" ] || [ "$DEMO_VAL" = "1" ] || [ "$DEMO_VAL" = "yes" ]; then
    .venv/bin/python -m app.cli seed
    .venv/bin/python -m app.cli import-samples
fi

echo "[6/6] Running installation health check..."
.venv/bin/python -m app.cli check
echo "Install complete. Start TaxPilot with: ./scripts/run.sh"
