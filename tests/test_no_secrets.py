"""Repository hygiene tests: no leaked API keys/secrets and complete .env.example."""

import re
from pathlib import Path

from app.config import Settings

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Google API key", re.compile(r"AIza[0-9A-Za-z\-_]{35}")),
    ("OpenAI-style key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("GitHub token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}\b")),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("Private key block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)

_SCAN_DIRS = ("app", "scripts", "tests", "docker", "docs")
_SCAN_ROOT_FILES = (
    "README.md",
    "AGENTS.md",
    ".env.example",
    "Dockerfile",
    "docker-compose.yml",
    "requirements.txt",
    "requirements-dev.txt",
)


def test_no_api_keys_or_private_keys_committed() -> None:
    """Scan source, scripts, docs, and tests for strings that look like real secrets."""
    hits: list[str] = []
    candidates: list[Path] = []
    for root_name in _SCAN_DIRS:
        root = Path(root_name)
        if root.exists():
            candidates.extend(p for p in root.rglob("*") if p.is_file())
    for fname in _SCAN_ROOT_FILES:
        p = Path(fname)
        if p.exists():
            candidates.append(p)

    for path in candidates:
        if any(part in {"__pycache__", ".venv", "data", "outputs"} for part in path.parts):
            continue
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".pdf", ".woff2", ".db", ".svg"}:
            continue
        if path.name == "test_no_secrets.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for label, pattern in _SECRET_PATTERNS:
            if pattern.search(text):
                hits.append(f"{path}: matched {label}")

    assert not hits, f"Potential secret(s) detected: {hits}"


def test_env_example_documents_all_settings_fields() -> None:
    """Verify .env.example includes every environment variable defined in Settings."""
    env_text = Path(".env.example").read_text(encoding="utf-8")
    defined_keys = {
        line.split("=", 1)[0].strip()
        for line in env_text.splitlines()
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    missing = [name for name in Settings.model_fields if name not in defined_keys]
    assert not missing, f"Missing Settings fields in .env.example: {missing}"
