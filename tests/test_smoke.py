"""Smoke test booting the app, logging in, and hitting every parameterless GET route."""

import re
from pathlib import Path

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db import Base, create_app_engine, get_db
from app.main import create_app
from app.models import Client, FinancialYear, User, UserRole
from app.services.auth import hash_password


def test_all_parameterless_get_routes_return_no_500(tmp_path: Path) -> None:
    """Boot app, log in as admin, and hit every parameterless GET route without 500s."""
    db_path = tmp_path / "smoke.db"
    engine = create_app_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    settings = Settings(
        _env_file=None,
        DATABASE_URL=f"sqlite:///{db_path}",
        STORAGE_DIR=tmp_path / "uploads",
        WATCH_DIR=tmp_path / "watch",
        SECRET_KEY="smoke-test-secret-key-0123456789",
    )

    with SessionFactory() as db:
        admin = User(
            email="smoke@demo.local",
            full_name="Smoke Admin",
            password_hash=hash_password("SmokePass#2026"),
            role=UserRole.ADMIN,
            is_active=True,
        )
        client = Client(name="Smoke Client", gstin="24AABCT1234F1ZW", state_code="24")
        db.add_all([admin, client])
        db.flush()
        db.add(
            FinancialYear(
                client_id=client.id,
                label="2026-27",
                start_date=__import__("datetime").date(2026, 4, 1),
                end_date=__import__("datetime").date(2027, 3, 31),
            )
        )
        db.commit()

    app = create_app()
    app.state.settings = settings
    app.state.session_factory = SessionFactory

    def _override_db():
        with SessionFactory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db

    try:
        with TestClient(app) as http:
            login_page = http.get("/login")
            assert login_page.status_code == 200
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
            assert m is not None
            resp = http.post(
                "/login",
                data={
                    "email": "smoke@demo.local",
                    "password": "SmokePass#2026",
                    "csrf_token": m.group(1),
                },
                follow_redirects=True,
            )
            assert resp.status_code == 200

            for route in app.routes:
                if not isinstance(route, APIRoute):
                    continue
                if "GET" not in (route.methods or set()):
                    continue
                if "{" in route.path:
                    continue
                if route.path == "/_styleguide":
                    continue
                r = http.get(route.path, follow_redirects=True)
                assert r.status_code < 500, f"GET {route.path} returned {r.status_code}"
    finally:
        engine.dispose()
