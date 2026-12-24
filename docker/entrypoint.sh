#!/bin/sh
set -e

echo "[entrypoint] Preparing /app/data directories..."
mkdir -p /app/data/uploads /app/data/watch
if [ ! -w /app/data ]; then
    echo "[entrypoint] ERROR: /app/data is not writable."
    exit 1
fi

echo "[entrypoint] Running database migrations..."
python -m app.cli migrate

DEMO_LOWER=$(printf '%s' "${DEMO_MODE:-false}" | tr '[:upper:]' '[:lower:]')
if [ "$DEMO_LOWER" = "true" ] || [ "$DEMO_LOWER" = "1" ] || [ "$DEMO_LOWER" = "yes" ]; then
    DB_EMPTY=$(python -c "
from sqlalchemy import func, select
from app.db import SessionLocal
from app.models import Client, Document
with SessionLocal() as db:
    clients = db.scalar(select(func.count(Client.id))) or 0
    docs = db.scalar(select(func.count(Document.id))) or 0
    print('yes' if (clients == 0 and docs == 0) else 'no')
")
    if [ "$DB_EMPTY" = "yes" ]; then
        echo "[entrypoint] Empty database in DEMO_MODE: seeding demo users and clients..."
        python -m app.cli seed
        if [ -n "${RENDER:-}" ]; then
            export WORKER_THREADS="${WORKER_THREADS:-1}"
            echo "[entrypoint] Render free-tier detected: enqueueing demo sample invoices for background processing (WORKER_THREADS=${WORKER_THREADS})..."
            python -m app.cli import-samples --enqueue-only --limit "${DEMO_SAMPLE_LIMIT:-60}"
        else
            echo "[entrypoint] Importing 150 synthetic sample invoices (this may take ~1-2 minutes)..."
            python -m app.cli import-samples
        fi
        echo "[entrypoint] Demo initialization complete."
    else
        echo "[entrypoint] Database already initialized; skipping demo seed/import."
    fi
fi

APP_PORT="${PORT:-8000}"
echo "[entrypoint] Starting TaxPilot on 0.0.0.0:${APP_PORT}..."
exec uvicorn app.main:app --host 0.0.0.0 --port "${APP_PORT}"
