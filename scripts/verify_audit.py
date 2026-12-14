"""Verify the tamper-evident SHA-256 hash chain in audit_log."""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import SessionLocal  # noqa: E402
from app.services.audit import verify_audit_chain  # noqa: E402


def main() -> int:
    """Run audit_log hash-chain verification and return 0 if intact, 1 if broken."""
    with SessionLocal() as db:
        result = verify_audit_chain(db)

    print(result.message)
    if not result.ok and result.reason:
        print(f"Reason: {result.reason}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
