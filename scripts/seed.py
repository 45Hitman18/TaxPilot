"""Idempotent database seed script for TaxPilot demo users, clients, and FY 2026-27.

Reads demo passwords from environment variables:
- ``SEED_ADMIN_PASSWORD`` (default: ``DemoAdmin#2026``)
- ``SEED_STAFF_PASSWORD`` (default: ``DemoStaff#2026``)
"""

import os
import secrets
import sys
from datetime import date
from pathlib import Path

from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.orm import Session

# Allow running directly as `python scripts/seed.py` as well as `python -m scripts.seed`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.db import SessionLocal  # noqa: E402
from app.gst.gstin import is_valid_gstin  # noqa: E402
from app.models import (  # noqa: E402
    Client,
    ClientMember,
    ClientSettings,
    FinancialYear,
    User,
    UserRole,
)

DEFAULT_ADMIN_PASSWORD = "DemoAdmin#2026"
DEFAULT_STAFF_PASSWORD = "DemoStaff#2026"
WATCH_FOLDER_SYSTEM_EMAIL = "watched-folder@system.local"
WATCH_FOLDER_SYSTEM_NAME = "Watched folder"

SEED_CLIENTS: tuple[dict[str, str], ...] = (
    {
        "name": "Navrang Textiles Pvt Ltd",
        "gstin": "24AABCT1234F1ZW",
        "state_code": "24",
    },
    {
        "name": "Sahyadri Precision Engineering LLP",
        "gstin": "27AAACM3025E1ZZ",
        "state_code": "27",
    },
    {
        "name": "Kaveri Cloud Components Pvt Ltd",
        "gstin": "29AABCK5123D1ZV",
        "state_code": "29",
    },
)


def _get_or_create_user(
    db: Session,
    *,
    email: str,
    full_name: str,
    password: str,
    role: UserRole,
    hasher: PasswordHasher,
) -> User:
    """Fetch an existing user by email or create one with an Argon2 password hash."""
    user = db.scalar(select(User).where(User.email == email))
    if user is not None:
        return user

    user = User(
        email=email,
        full_name=full_name,
        password_hash=hasher.hash(password),
        role=role,
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _get_or_create_client(
    db: Session,
    *,
    name: str,
    gstin: str,
    state_code: str,
) -> Client:
    """Fetch an existing client by GSTIN or create a validated client record."""
    if not is_valid_gstin(gstin):
        raise ValueError(
            f"Invalid seed GSTIN for client '{name}': expected valid GSTIN checksum, got '{gstin}'."
        )

    client = db.scalar(select(Client).where(Client.gstin == gstin))
    if client is not None:
        return client

    client = Client(name=name, gstin=gstin, state_code=state_code)
    db.add(client)
    db.flush()
    return client


def _ensure_membership(db: Session, *, user_id: int, client_id: int) -> None:
    """Ensure a user-client membership row exists."""
    existing = db.get(ClientMember, (user_id, client_id))
    if existing is None:
        db.add(ClientMember(user_id=user_id, client_id=client_id))


def _ensure_financial_year(
    db: Session,
    *,
    client_id: int,
    label: str = "2026-27",
    start_date: date = date(2026, 4, 1),
    end_date: date = date(2027, 3, 31),
) -> FinancialYear:
    """Ensure the specified financial year exists for the given client."""
    fy = db.scalar(
        select(FinancialYear).where(
            FinancialYear.client_id == client_id,
            FinancialYear.label == label,
        )
    )
    if fy is not None:
        return fy

    fy = FinancialYear(
        client_id=client_id,
        label=label,
        start_date=start_date,
        end_date=end_date,
    )
    db.add(fy)
    db.flush()
    return fy


def _ensure_client_settings(db: Session, *, client: Client) -> ClientSettings:
    """Ensure a ClientSettings row with default Tally/ledger mappings exists."""
    settings_row = db.get(ClientSettings, client.id)
    if settings_row is not None:
        return settings_row

    settings_row = ClientSettings(
        client_id=client.id,
        tally_company_name=client.name,
    )
    db.add(settings_row)
    db.flush()
    return settings_row


def seed_database(db: Session, *, demo_mode: bool | None = None) -> dict[str, object]:
    """Idempotently seed clients, FY 2026-27, and users (demo only if DEMO_MODE=true)."""
    if demo_mode is None:
        demo_mode = os.getenv("DEMO_MODE", "").strip().lower() in {"1", "true", "yes"}

    env_admin_email = (os.getenv("SEED_ADMIN_EMAIL") or "").strip().lower()
    env_admin_password = os.getenv("SEED_ADMIN_PASSWORD") or ""
    hasher = PasswordHasher()

    admin: User | None = None
    staff_west: User | None = None
    staff_south: User | None = None

    if env_admin_email and env_admin_password:
        admin = _get_or_create_user(
            db,
            email=env_admin_email,
            full_name="Firm Administrator",
            password=env_admin_password,
            role=UserRole.ADMIN,
            hasher=hasher,
        )
    elif demo_mode:
        admin = _get_or_create_user(
            db,
            email="admin@demo.local",
            full_name="Firm Administrator",
            password=DEFAULT_ADMIN_PASSWORD,
            role=UserRole.ADMIN,
            hasher=hasher,
        )

    if demo_mode:
        staff_password = os.getenv("SEED_STAFF_PASSWORD") or DEFAULT_STAFF_PASSWORD
        staff_west = _get_or_create_user(
            db,
            email="staff.west@demo.local",
            full_name="Asha Patel (Staff - West)",
            password=staff_password,
            role=UserRole.STAFF,
            hasher=hasher,
        )
        staff_south = _get_or_create_user(
            db,
            email="staff.south@demo.local",
            full_name="Rohan Rao (Staff - South)",
            password=staff_password,
            role=UserRole.STAFF,
            hasher=hasher,
        )

    clients: list[Client] = []
    for spec in SEED_CLIENTS:
        client = _get_or_create_client(
            db,
            name=spec["name"],
            gstin=spec["gstin"],
            state_code=spec["state_code"],
        )
        _ensure_financial_year(db, client_id=client.id)
        _ensure_client_settings(db, client=client)
        clients.append(client)

    # Disjoint per-client isolation for the two staff accounts:
    # staff.west -> Gujarat (24) & Maharashtra (27); staff.south -> Karnataka (29)
    if staff_west is not None:
        _ensure_membership(db, user_id=staff_west.id, client_id=clients[0].id)
        _ensure_membership(db, user_id=staff_west.id, client_id=clients[1].id)
    if staff_south is not None:
        _ensure_membership(db, user_id=staff_south.id, client_id=clients[2].id)

    # Ensure the non-interactive system user for watched-folder intake exists
    watch_user = db.scalar(select(User).where(User.email == WATCH_FOLDER_SYSTEM_EMAIL))
    if watch_user is None:
        watch_user = User(
            email=WATCH_FOLDER_SYSTEM_EMAIL,
            full_name=WATCH_FOLDER_SYSTEM_NAME,
            password_hash=hasher.hash(secrets.token_urlsafe(32)),
            role=UserRole.STAFF,
            is_active=False,
        )
        db.add(watch_user)
        db.flush()

    db.commit()

    logins: list[dict[str, str]] = []
    if admin is not None:
        pw_used = (
            env_admin_password
            if (env_admin_email and env_admin_password)
            else DEFAULT_ADMIN_PASSWORD
        )
        logins.append(
            {
                "email": admin.email,
                "password": pw_used,
                "role": admin.role.value,
                "clients": "All clients (admin)",
            }
        )
    if staff_west is not None:
        logins.append(
            {
                "email": staff_west.email,
                "password": staff_password,
                "role": staff_west.role.value,
                "clients": f"{clients[0].name} ({clients[0].state_code}), "
                f"{clients[1].name} ({clients[1].state_code})",
            }
        )
    if staff_south is not None:
        logins.append(
            {
                "email": staff_south.email,
                "password": staff_password,
                "role": staff_south.role.value,
                "clients": f"{clients[2].name} ({clients[2].state_code})",
            }
        )

    return {
        "logins": logins,
        "clients": clients,
    }


def main() -> None:
    """Run the database seed script and print demo login credentials."""
    with SessionLocal() as db:
        result = seed_database(db)

    print("TaxPilot seed completed (FY 2026-27):")
    print("-" * 72)
    for entry in result["logins"]:  # type: ignore[attr-defined]
        print(
            f"Role: {entry['role']:<5} | Email: {entry['email']:<22} | "
            f"Password: {entry['password']} | Access: {entry['clients']}"
        )
    print("-" * 72)


if __name__ == "__main__":
    main()
