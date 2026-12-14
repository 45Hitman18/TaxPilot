"""Authentication, Argon2id password hashing, rate limiting, and admin user management."""

import logging
import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from app.models import AuditAction, AuditLog, Client, ClientMember, LoginAttempt, User, UserRole
from app.services.audit import audited

logger = logging.getLogger(__name__)

_PASSWORD_HASHER = PasswordHasher()
_DUMMY_HASH = _PASSWORD_HASHER.hash("DummyConstantTimingPassword#2026")
_MIN_PASSWORD_LEN = 10
_RATE_WINDOW_MINUTES = 10
_MAX_EMAIL_FAILURES = 5
_MAX_IP_FAILURES = 20


class PasswordPolicyError(ValueError):
    """Raised when a password fails complexity or email-equality requirements."""


class AuthRateLimitError(Exception):
    """Raised when login attempts exceed per-email or per-IP thresholds."""

    def __init__(self, retry_minutes: int) -> None:
        self.retry_minutes = max(1, retry_minutes)
        super().__init__(f"Too many attempts. Try again in {self.retry_minutes} minutes")


class AuthServiceError(ValueError):
    """Raised on invalid user administration actions (e.g. deactivating last admin)."""


def validate_password_policy(password: str, email: str) -> None:
    """Enforce minimum 10-char length and forbid password == email."""
    if len(password) < _MIN_PASSWORD_LEN:
        raise PasswordPolicyError(
            f"Password too short: expected at least {_MIN_PASSWORD_LEN} characters, "
            f"got {len(password)}."
        )
    if password.strip().lower() == email.strip().lower():
        raise PasswordPolicyError(
            "Invalid password: expected a password different from your email address."
        )


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    return _PASSWORD_HASHER.hash(password)


def _verify_hash(password_hash: str, password: str) -> bool:
    """Verify plaintext password against an Argon2id hash."""
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, password))
    except (VerifyMismatchError, InvalidHashError):
        return False


def _utc_naive_or_aware_cutoff(minutes: int) -> datetime:
    """Return UTC cutoff timestamp for rate-limit window queries."""
    return datetime.now(UTC) - timedelta(minutes=minutes)


def _minutes_remaining(oldest_attempt: datetime | None) -> int:
    """Compute remaining minutes (1..10) until the rate-limit window expires."""
    if oldest_attempt is None:
        return _RATE_WINDOW_MINUTES
    now = datetime.now(UTC)
    ts = oldest_attempt if oldest_attempt.tzinfo is not None else oldest_attempt.replace(tzinfo=UTC)
    unlock_at = ts + timedelta(minutes=_RATE_WINDOW_MINUTES)
    secs = max(1.0, (unlock_at - now).total_seconds())
    return max(1, math.ceil(secs / 60.0))


def check_login_rate_limit(db: Session, *, email: str, ip: str) -> None:
    """Raise AuthRateLimitError if email (>=5) or ip (>=20) failed within 10 minutes."""
    cutoff = _utc_naive_or_aware_cutoff(_RATE_WINDOW_MINUTES)
    email_clean = email.strip().lower()

    email_failures = list(
        db.scalars(
            select(LoginAttempt.created_at)
            .where(
                LoginAttempt.email == email_clean,
                LoginAttempt.success.is_(False),
                LoginAttempt.created_at >= cutoff,
            )
            .order_by(LoginAttempt.created_at.asc())
        ).all()
    )
    if len(email_failures) >= _MAX_EMAIL_FAILURES:
        raise AuthRateLimitError(_minutes_remaining(email_failures[0]))

    ip_failures = list(
        db.scalars(
            select(LoginAttempt.created_at)
            .where(
                LoginAttempt.ip == ip,
                LoginAttempt.success.is_(False),
                LoginAttempt.created_at >= cutoff,
            )
            .order_by(LoginAttempt.created_at.asc())
        ).all()
    )
    if len(ip_failures) >= _MAX_IP_FAILURES:
        raise AuthRateLimitError(_minutes_remaining(ip_failures[0]))


@audited(action=AuditAction.LOGIN)
def authenticate_user(
    db: Session,
    *,
    email: str,
    password: str,
    ip: str,
) -> User | None:
    """Authenticate email/password with brute-force limits, rehashing, and audit logs."""
    email_clean = email.strip().lower()
    check_login_rate_limit(db, email=email_clean, ip=ip)

    user = db.scalar(select(User).where(func.lower(User.email) == email_clean))
    target_hash = user.password_hash if user is not None else _DUMMY_HASH
    password_ok = _verify_hash(target_hash, password)

    if user is None or not user.is_active or not password_ok:
        db.add(LoginAttempt(email=email_clean, ip=ip, success=False))
        db.add(
            AuditLog(
                user_id=None,
                client_id=None,
                entity_type="auth",
                entity_id="login",
                action=AuditAction.LOGIN,
                field="email",
                old_value=None,
                new_value=f"failed:{email_clean}",
            )
        )
        db.commit()
        return None

    if _PASSWORD_HASHER.check_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)

    db.add(LoginAttempt(email=email_clean, ip=ip, success=True))
    db.add(
        AuditLog(
            user_id=user.id,
            client_id=None,
            entity_type="auth",
            entity_id=str(user.id),
            action=AuditAction.LOGIN,
            field="email",
            old_value=None,
            new_value=f"success:{user.email}",
        )
    )
    db.commit()
    db.refresh(user)
    return user


@audited(action=AuditAction.LOGIN)
def record_logout(db: Session, user: User) -> None:
    """Write an audit log row when a user explicitly signs out."""
    db.add(
        AuditLog(
            user_id=user.id,
            client_id=None,
            entity_type="auth",
            entity_id=str(user.id),
            action=AuditAction.LOGIN,
            field="session",
            old_value=user.email,
            new_value="logout",
        )
    )
    db.commit()


@audited(action=AuditAction.UPDATE)
def change_own_password(
    db: Session,
    user: User,
    *,
    current_password: str,
    new_password: str,
) -> User:
    """Verify current password, apply new Argon2id hash, and bump session_version."""
    if not _verify_hash(user.password_hash, current_password):
        raise PasswordPolicyError(
            "Current password is incorrect: expected your existing password."
        )
    validate_password_policy(new_password, user.email)

    user.password_hash = hash_password(new_password)
    user.session_version += 1
    user.must_change_password = False
    db.add(
        AuditLog(
            user_id=user.id,
            client_id=None,
            entity_type="user",
            entity_id=str(user.id),
            action=AuditAction.UPDATE,
            field="password",
            old_value=None,
            new_value="password_changed",
        )
    )
    db.commit()
    db.refresh(user)
    return user


def _active_admin_count(db: Session) -> int:
    """Return count of active users with role ADMIN."""
    return int(
        db.scalar(
            select(func.count(User.id)).where(
                User.role == UserRole.ADMIN,
                User.is_active.is_(True),
            )
        )
        or 0
    )


def list_users_with_clients(db: Session) -> list[User]:
    """Return all users ordered by id with client memberships eager-loaded."""
    return list(
        db.scalars(
            select(User)
            .options(joinedload(User.client_memberships).joinedload(ClientMember.client))
            .order_by(User.id.asc())
        )
        .unique()
        .all()
    )


@audited(action=AuditAction.CREATE)
def create_user_account(
    db: Session,
    *,
    actor: User,
    email: str,
    full_name: str,
    role: UserRole,
    temporary_password: str,
    client_ids: Sequence[int],
) -> User:
    """Create a staff/admin user with initial client assignments and audit trail."""
    email_clean = email.strip().lower()
    name_clean = full_name.strip()
    if not email_clean or "@" not in email_clean:
        raise AuthServiceError(f"Invalid email: expected a valid address, got {email!r}.")
    if not name_clean:
        raise AuthServiceError("Full name is required: expected non-empty name.")
    validate_password_policy(temporary_password, email_clean)

    existing = db.scalar(select(User).where(func.lower(User.email) == email_clean))
    if existing is not None:
        raise AuthServiceError(
            f"Duplicate email '{email_clean}': a user with this email already exists."
        )

    new_user = User(
        email=email_clean,
        full_name=name_clean,
        password_hash=hash_password(temporary_password),
        role=role,
        is_active=True,
        session_version=1,
        must_change_password=True,
    )
    db.add(new_user)
    db.flush()

    if client_ids:
        valid_clients = set(
            db.scalars(select(Client.id).where(Client.id.in_(list(client_ids)))).all()
        )
        for cid in sorted(valid_clients):
            db.add(ClientMember(user_id=new_user.id, client_id=cid))

    db.add(
        AuditLog(
            user_id=actor.id,
            client_id=None,
            entity_type="user",
            entity_id=str(new_user.id),
            action=AuditAction.CREATE,
            field="email",
            old_value=None,
            new_value=f"{new_user.email} ({new_user.role.value})",
        )
    )
    db.commit()
    db.refresh(new_user)
    return new_user


@audited(action=AuditAction.UPDATE)
def update_user_clients_and_role(
    db: Session,
    *,
    actor: User,
    target_user_id: int,
    role: UserRole,
    client_ids: Sequence[int],
) -> User:
    """Update a user's role and assigned clients, protecting the last active admin."""
    target = db.get(User, target_user_id)
    if target is None:
        raise AuthServiceError(f"User not found: id={target_user_id}.")

    if target.role == UserRole.ADMIN and role != UserRole.ADMIN and target.is_active:
        if _active_admin_count(db) <= 1:
            raise AuthServiceError(
                "Cannot demote the last active administrator: "
                "at least one active admin is required."
            )

    old_role = target.role.value
    if target.role != role:
        target.role = role
        target.session_version += 1
        db.add(
            AuditLog(
                user_id=actor.id,
                client_id=None,
                entity_type="user",
                entity_id=str(target.id),
                action=AuditAction.UPDATE,
                field="role",
                old_value=old_role,
                new_value=role.value,
            )
        )

    existing_members = list(
        db.scalars(select(ClientMember).where(ClientMember.user_id == target.id)).all()
    )
    old_ids = sorted(m.client_id for m in existing_members)
    new_ids = sorted(set(client_ids))
    if old_ids != new_ids:
        for m in existing_members:
            db.delete(m)
        db.flush()
        for cid in new_ids:
            db.add(ClientMember(user_id=target.id, client_id=cid))
        db.add(
            AuditLog(
                user_id=actor.id,
                client_id=None,
                entity_type="user",
                entity_id=str(target.id),
                action=AuditAction.UPDATE,
                field="client_ids",
                old_value=",".join(str(x) for x in old_ids),
                new_value=",".join(str(x) for x in new_ids),
            )
        )

    db.commit()
    db.refresh(target)
    return target


@audited(action=AuditAction.UPDATE)
def set_user_active_state(
    db: Session,
    *,
    actor: User,
    target_user_id: int,
    is_active: bool,
) -> User:
    """Activate or deactivate a user, protecting the last active admin."""
    target = db.get(User, target_user_id)
    if target is None:
        raise AuthServiceError(f"User not found: id={target_user_id}.")

    if not is_active and target.role == UserRole.ADMIN and target.is_active:
        if _active_admin_count(db) <= 1:
            raise AuthServiceError(
                "Cannot deactivate the last active administrator: "
                "at least one active admin is required."
            )

    old_state = str(target.is_active)
    target.is_active = is_active
    if not is_active:
        target.session_version += 1

    db.add(
        AuditLog(
            user_id=actor.id,
            client_id=None,
            entity_type="user",
            entity_id=str(target.id),
            action=AuditAction.UPDATE,
            field="is_active",
            old_value=old_state,
            new_value=str(is_active),
        )
    )
    db.commit()
    db.refresh(target)
    return target


@audited(action=AuditAction.UPDATE)
def admin_reset_user_password(
    db: Session,
    *,
    actor: User,
    target_user_id: int,
    temporary_password: str,
) -> User:
    """Reset a user's password, bump session_version, and require change on next login."""
    target = db.get(User, target_user_id)
    if target is None:
        raise AuthServiceError(f"User not found: id={target_user_id}.")

    validate_password_policy(temporary_password, target.email)
    target.password_hash = hash_password(temporary_password)
    target.session_version += 1
    target.must_change_password = True

    db.add(
        AuditLog(
            user_id=actor.id,
            client_id=None,
            entity_type="user",
            entity_id=str(target.id),
            action=AuditAction.UPDATE,
            field="password_reset",
            old_value=None,
            new_value="must_change_password=true",
        )
    )
    db.commit()
    db.refresh(target)
    return target
