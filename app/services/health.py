"""System health, dependency probes, 60s-cached LLM check, and fix hints."""

from __future__ import annotations

import logging
import os
import shutil
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytesseract
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_app_version, get_settings
from app.models import User
from app.web.auth import get_oldest_waiting_document_age_seconds, get_processing_queue_depth

logger = logging.getLogger(__name__)

_BUILD_TIME: str = os.getenv("BUILD_TIME") or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
_LLM_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_LLM_CACHE_TTL_SECONDS = 60.0


def _check_db_and_migration(db: Session) -> dict[str, Any]:
    """Verify DB connectivity and whether Alembic revision matches head."""
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.warning("Health DB probe failed: %s", exc)
        return {
            "ok": False,
            "status": "error",
            "revision": None,
            "head": None,
            "detail": f"Database unreachable: {exc}",
            "fix": "Check DATABASE_URL and ensure SQLite/Postgres is accessible.",
        }

    expected_head: str | None = None
    try:
        repo_root = Path(__file__).resolve().parent.parent.parent
        cfg = Config(str(repo_root / "alembic.ini"))
        cfg.set_main_option("script_location", str(repo_root / "alembic"))
        expected_head = ScriptDirectory.from_config(cfg).get_current_head()
    except Exception:
        expected_head = None

    current_rev: str | None = None
    try:
        current_rev = db.execute(text("SELECT version_num FROM alembic_version LIMIT 1")).scalar()
    except Exception:
        current_rev = None

    if expected_head and current_rev and current_rev != expected_head:
        return {
            "ok": True,
            "status": "warning",
            "revision": current_rev,
            "head": expected_head,
            "detail": f"Connected, migration at {current_rev} (head is {expected_head})",
            "fix": "Run 'python -m app.cli migrate' to apply pending migrations.",
        }

    rev_note = f"revision {current_rev}" if current_rev else "connected"
    return {
        "ok": True,
        "status": "ok",
        "revision": current_rev,
        "head": expected_head,
        "detail": f"Connected ({rev_note})",
        "fix": "",
    }


def _check_tesseract(app_settings: Settings) -> dict[str, Any]:
    """Check whether Tesseract OCR binary is installed and callable."""
    if app_settings.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = app_settings.TESSERACT_CMD
    try:
        version = str(pytesseract.get_tesseract_version())
        return {
            "ok": True,
            "status": "ok",
            "version": version,
            "detail": f"Available (v{version})",
            "fix": "",
        }
    except Exception:
        return {
            "ok": False,
            "status": "error",
            "version": None,
            "detail": "Missing — Tesseract OCR binary not found",
            "fix": "Install Tesseract OCR and set TESSERACT_CMD in .env.",
        }


def _check_llm_provider(app_settings: Settings) -> dict[str, Any]:
    """Check LLM provider configuration/reachability, cached 60s, never sending invoice data."""
    provider = app_settings.LLM_PROVIDER
    now = time.monotonic()
    cached = _LLM_CACHE.get(provider)
    if cached is not None and (now - cached[0]) < _LLM_CACHE_TTL_SECONDS:
        return cached[1]

    if provider == "rule":
        res = {
            "ok": True,
            "status": "ok",
            "provider": provider,
            "detail": "rule (offline deterministic extractor)",
            "fix": "",
        }
    elif provider == "ollama":
        try:
            url = f"{app_settings.OLLAMA_URL.rstrip('/')}/api/tags"
            resp = httpx.get(url, timeout=3.0)
            if resp.status_code < 400:
                res = {
                    "ok": True,
                    "status": "ok",
                    "provider": provider,
                    "detail": f"ollama reachable at {app_settings.OLLAMA_URL}",
                    "fix": "",
                }
            else:
                res = {
                    "ok": False,
                    "status": "warning",
                    "provider": provider,
                    "detail": f"ollama returned HTTP {resp.status_code}",
                    "fix": "Start Ollama or switch LLM_PROVIDER=rule.",
                }
        except Exception as exc:
            res = {
                "ok": False,
                "status": "warning",
                "provider": provider,
                "detail": f"ollama unreachable ({exc})",
                "fix": "Start Ollama service or switch LLM_PROVIDER=rule.",
            }
    else:
        has_key = bool((app_settings.LLM_API_KEY or "").strip())
        res = {
            "ok": has_key,
            "status": "ok" if has_key else "warning",
            "provider": provider,
            "detail": (
                f"{provider} configured (API key present)"
                if has_key
                else f"{provider} selected but LLM_API_KEY is empty"
            ),
            "fix": "" if has_key else "Set LLM_API_KEY in .env or switch LLM_PROVIDER=rule.",
        }

    _LLM_CACHE[provider] = (now, res)
    return res


def collect_health_details(
    *,
    db: Session,
    request: Request,
    app_settings: Settings | None = None,
    user: User | None = None,
) -> dict[str, Any]:
    """Gather comprehensive system health diagnostics and overall ok/degraded/down status."""
    cfg = app_settings or get_settings()
    db_info = _check_db_and_migration(db)
    ocr_info = _check_tesseract(cfg)
    llm_info = _check_llm_provider(cfg)

    worker = getattr(request.app.state, "worker", None)
    worker_alive = worker is not None and worker.is_running
    worker_hb = worker.last_heartbeat if worker is not None else None

    watcher = getattr(request.app.state, "watcher", None)
    watch_snap = watcher.status_snapshot() if watcher is not None else None

    storage_dir = cfg.STORAGE_DIR
    storage_dir.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(str(storage_dir))
    free_mb = int(disk.free // (1024 * 1024))
    free_gb = Decimal(disk.free) / Decimal(1024**3)
    storage_ok = free_mb >= cfg.MIN_FREE_MB

    queue_depth = get_processing_queue_depth(db, user) if user is not None else 0
    oldest_age = get_oldest_waiting_document_age_seconds(db) if db_info["ok"] else None

    if not db_info["ok"]:
        overall = "down"
    elif not ocr_info["ok"] or not storage_ok or (worker is not None and not worker_alive):
        overall = "degraded"
    else:
        overall = "ok"

    return {
        "status": overall,
        "app_version": get_app_version(),
        "build_time": _BUILD_TIME,
        "db": db_info,
        "tesseract": ocr_info,
        "llm": llm_info,
        "worker": {
            "alive": worker_alive,
            "last_heartbeat": worker_hb.isoformat() if worker_hb else None,
        },
        "watcher": {
            "enabled": watch_snap.enabled if watch_snap else cfg.WATCH_ENABLED,
            "running": watch_snap.running if watch_snap else False,
            "last_scan_at": (
                watch_snap.last_scan_at.isoformat()
                if watch_snap and watch_snap.last_scan_at
                else None
            ),
            "files_waiting": watch_snap.files_waiting if watch_snap else 0,
            "watch_dir": str(cfg.WATCH_DIR),
        },
        "queue_depth": queue_depth,
        "oldest_waiting_age_seconds": oldest_age,
        "storage": {
            "ok": storage_ok,
            "free_mb": free_mb,
            "free_gb": f"{free_gb:.2f}",
            "path": str(storage_dir),
        },
    }
