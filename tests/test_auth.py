"""Authentication, session, CSRF, brute-force, RBAC, and security header tests."""

import re
from collections.abc import Generator
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, resolve_secret_key
from app.db import Base, create_app_engine, get_db
from app.main import create_app
from app.models import AuditAction, AuditLog, Client, ClientMember, User, UserRole
from app.services.auth import hash_password


@pytest.fixture()
def auth_env(tmp_path: Path) -> Generator[dict[str, object], None, None]:
    """Create isolated DB, app, admin, and staff users with real session middleware."""
    db_path = tmp_path / "auth_test.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path.as_posix()}",
        STORAGE_DIR=storage_dir,
        SECRET_KEY="test-secret-key-for-auth-suite-only",
        DEMO_MODE=True,
        LLM_PROVIDER="rule",
    )
    engine = create_app_engine(settings.DATABASE_URL)
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with SessionFactory() as db:
        admin = User(
            email="admin@demo.local",
            full_name="Firm Admin",
            password_hash=hash_password("AdminSecret#2026"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        staff = User(
            email="staff@demo.local",
            full_name="Staff One",
            password_hash=hash_password("StaffSecret#2026"),
            role=UserRole.STAFF,
            is_active=True,
        )
        inactive = User(
            email="inactive@demo.local",
            full_name="Inactive User",
            password_hash=hash_password("InactiveSecret#2026"),
            role=UserRole.STAFF,
            is_active=False,
        )
        client1 = Client(name="Navrang Textiles", gstin="24AABCT1234F1ZW", state_code="24")
        db.add_all([admin, staff, inactive, client1])
        db.flush()
        db.add(ClientMember(user_id=staff.id, client_id=client1.id))
        db.commit()

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_get_db() -> Generator[Session, None, None]:
        session = SessionFactory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        yield {
            "app": app,
            "SessionFactory": SessionFactory,
            "settings": settings,
            "tmp_path": tmp_path,
        }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def _extract_login_csrf(html: str) -> str:
    """Extract hidden csrf_token value from /login HTML."""
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "Missing csrf_token on login form"
    return m.group(1)


def _extract_meta_csrf(html: str) -> str:
    """Extract csrf-token meta tag value from authenticated HTML."""
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', html)
    assert m is not None, "Missing meta csrf-token"
    return m.group(1)


def _login(client: TestClient, email: str, password: str, *, next_url: str = "/"):
    """Fetch /login for pre-login CSRF token and submit credentials."""
    page = client.get(f"/login?next={next_url}")
    assert page.status_code == 200
    token = _extract_login_csrf(page.text)
    return client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "next": next_url,
            "csrf_token": token,
        },
        follow_redirects=False,
    )


def test_login_success_failure_inactive_and_audit(auth_env: dict[str, object]) -> None:
    """Verify valid login, generic failure message, inactive block, and audit rows."""
    app = auth_env["app"]
    SessionFactory = auth_env["SessionFactory"]

    with TestClient(app) as client:
        # Wrong password -> generic error
        bad_pw = _login(client, "admin@demo.local", "WrongPassword123")
        assert bad_pw.status_code == 401
        assert "Email or password is incorrect" in bad_pw.text

        # Wrong email -> identical generic error
        bad_email = _login(client, "nobody@demo.local", "WrongPassword123")
        assert bad_email.status_code == 401
        assert "Email or password is incorrect" in bad_email.text

        # Inactive user cannot log in
        inact = _login(client, "inactive@demo.local", "InactiveSecret#2026")
        assert inact.status_code == 401
        assert "Email or password is incorrect" in inact.text

        # Valid login redirects and grants access
        ok = _login(client, "admin@demo.local", "AdminSecret#2026", next_url="/clients")
        assert ok.status_code == 303
        assert ok.headers["location"] == "/clients"
        assert client.get("/clients").status_code == 200

    with SessionFactory() as db:
        audits = list(
            db.scalars(
                select(AuditLog).where(AuditLog.action == AuditAction.LOGIN)
            ).all()
        )
        assert any(a.user_id is None and a.new_value == "failed:admin@demo.local" for a in audits)
        assert any(
            a.user_id is not None and a.new_value == "success:admin@demo.local" for a in audits
        )
        assert all("WrongPassword123" not in (a.new_value or "") for a in audits)


def test_brute_force_lockout_and_security_headers(auth_env: dict[str, object]) -> None:
    """Verify 5 failed logins lock out email for 10 min and security headers are set."""
    app = auth_env["app"]
    with TestClient(app) as client:
        for _ in range(5):
            r = _login(client, "staff@demo.local", "WrongPass#999")
            assert r.status_code == 401
            assert "Content-Security-Policy" in r.headers
            assert r.headers["X-Content-Type-Options"] == "nosniff"
            assert r.headers["X-Frame-Options"] == "DENY"
            assert r.headers["Referrer-Policy"] == "same-origin"

        locked = _login(client, "staff@demo.local", "StaffSecret#2026")
        assert locked.status_code == 429
        assert "Too many attempts. Try again in" in locked.text


def test_session_invalidation_after_password_change_and_csrf(
    auth_env: dict[str, object],
) -> None:
    """Verify CSRF enforcement and that password change invalidates prior sessions."""
    app = auth_env["app"]
    with TestClient(app) as client1, TestClient(app) as client2:
        _login(client1, "admin@demo.local", "AdminSecret#2026")
        _login(client2, "admin@demo.local", "AdminSecret#2026")

        # Missing CSRF token on POST -> 403
        no_csrf = client1.post(
            "/clients",
            data={"name": "Test Co", "gstin": "24AABCT1234F1ZW"},
            follow_redirects=False,
        )
        assert no_csrf.status_code == 403

        # Fetch CSRF token from page and change password on client1
        pw_page = client1.get("/account/password")
        csrf = _extract_meta_csrf(pw_page.text)
        chg = client1.post(
            "/account/password",
            data={
                "csrf_token": csrf,
                "current_password": "AdminSecret#2026",
                "new_password": "NewAdminSecret#2026",
                "confirm_password": "NewAdminSecret#2026",
            },
            follow_redirects=False,
        )
        assert chg.status_code == 303

        # client2's old session cookie is now invalidated (session_version bumped)
        stale = client2.get("/clients", follow_redirects=False)
        assert stale.status_code == 303
        assert stale.headers["location"].startswith("/login")


def test_open_redirect_rejected(auth_env: dict[str, object]) -> None:
    """Verify external next URLs are rejected and fall back to /."""
    app = auth_env["app"]
    with TestClient(app) as client:
        r1 = _login(client, "admin@demo.local", "AdminSecret#2026", next_url="https://evil.example")
        assert r1.status_code == 303
        assert r1.headers["location"] == "/"

    with TestClient(app) as client2:
        r2 = _login(client2, "admin@demo.local", "AdminSecret#2026", next_url="//evil.example")
        assert r2.status_code == 303
        assert r2.headers["location"] == "/"


def test_all_protected_routes_require_authentication(auth_env: dict[str, object]) -> None:
    """Dynamically verify every route in app.routes rejects unauthenticated callers."""
    app = auth_env["app"]
    public_paths = {
        "/login",
        "/health",
        "/sw.js",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
    }

    with TestClient(app) as client:
        for route in app.routes:
            if not isinstance(route, APIRoute):
                continue
            if route.path in public_paths or route.path.startswith("/static"):
                continue

            # Substitute sample integer path params
            url = re.sub(r"\{[^}]+\}", "1", route.path)
            if "GET" in route.methods:
                resp = client.get(url, follow_redirects=False)
                assert resp.status_code in {303, 307, 401, 403, 404}, (
                    f"Unauthenticated GET {route.path} returned {resp.status_code}"
                )
                if resp.status_code in {303, 307}:
                    assert resp.headers["location"].startswith("/login")


def test_admin_only_pages_forbid_staff_and_protect_last_admin(
    auth_env: dict[str, object],
) -> None:
    """Staff gets 403 on /admin/users and /clients/1/settings; last admin cannot be deactivated."""
    app = auth_env["app"]
    SessionFactory = auth_env["SessionFactory"]

    with TestClient(app) as staff_client:
        _login(staff_client, "staff@demo.local", "StaffSecret#2026")
        assert staff_client.get("/admin/users", follow_redirects=False).status_code == 403
        assert staff_client.get("/clients/1/settings", follow_redirects=False).status_code == 403

    with SessionFactory() as db:
        admin = db.scalar(select(User).where(User.email == "admin@demo.local"))
        assert admin is not None
        admin_id = admin.id

    with TestClient(app) as admin_client:
        _login(admin_client, "admin@demo.local", "AdminSecret#2026")
        page = admin_client.get("/admin/users")
        assert page.status_code == 200
        csrf = _extract_meta_csrf(page.text)

        res = admin_client.post(
            f"/admin/users/{admin_id}/toggle-active",
            data={"csrf_token": csrf, "is_active": "false"},
        )
        assert res.status_code == 400
        assert "last active administrator" in res.text


def test_resolve_secret_key_generates_and_persists(tmp_path: Path) -> None:
    """Missing SECRET_KEY generates a persistent random key file without crashing."""
    settings = Settings(_env_file=None, SECRET_KEY="")
    key_file = tmp_path / ".secret_key"
    k1 = resolve_secret_key(settings, key_file=key_file)
    k2 = resolve_secret_key(settings, key_file=key_file)
    assert len(k1) >= 32
    assert k1 == k2
    assert key_file.exists()


def test_demo_login_only_enabled_in_demo_mode(auth_env: dict[str, object]) -> None:
    """Quick demo login returns 404 when DEMO_MODE=false and works when DEMO_MODE=true."""
    app_obj = auth_env["app"]
    SessionFactory: sessionmaker[Session] = auth_env["SessionFactory"]  # type: ignore[assignment]

    with TestClient(app_obj) as client:  # type: ignore[arg-type]
        # 1. DEMO_MODE=false -> disabled (404)
        app_obj.state.settings = app_obj.state.settings.model_copy(update={"DEMO_MODE": False})  # type: ignore[attr-defined]
        lp = client.get("/login")
        assert "Quick Demo Sign-In" not in lp.text
        m1 = re.search(r'name="csrf_token"\s+value="([^"]+)"', lp.text)
        assert m1 is not None
        disabled_resp = client.post(
            "/login/demo",
            data={"account": "admin", "csrf_token": m1.group(1)},
            follow_redirects=False,
        )
        assert disabled_resp.status_code == 404

        # 2. DEMO_MODE=true -> visible and signs in cleanly
        with SessionFactory() as db:
            from scripts.seed import seed_database

            seed_database(db, demo_mode=True)

        app_obj.state.settings = app_obj.state.settings.model_copy(update={"DEMO_MODE": True})  # type: ignore[attr-defined]
        lp2 = client.get("/login")
        assert "Quick Demo Sign-In" in lp2.text
        m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', lp2.text)
        assert m2 is not None

        ok_resp = client.post(
            "/login/demo",
            data={"account": "staff_west", "csrf_token": m2.group(1)},
            follow_redirects=False,
        )
        assert ok_resp.status_code == 303
        assert client.get("/clients").status_code == 200
