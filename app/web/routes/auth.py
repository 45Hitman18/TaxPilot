"""Web routes for login, logout, password change, and admin user management."""

import os
import secrets

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db import get_db
from app.models import Client, User, UserRole
from app.services.auth import (
    AuthRateLimitError,
    AuthServiceError,
    PasswordPolicyError,
    admin_reset_user_password,
    authenticate_user,
    change_own_password,
    create_user_account,
    list_users_with_clients,
    record_logout,
    set_user_active_state,
    update_user_clients_and_role,
)
from app.web.auth import (
    clear_session,
    get_accessible_clients,
    get_current_user,
    get_or_create_login_csrf_token,
    is_safe_redirect_target,
    require_admin,
    rotate_session_for_user,
)

router = APIRouter()


def _client_ip(request: Request) -> str:
    """Extract client IP address cleanly."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    next: str | None = None,
    error: str | None = None,
    expired: int = 0,
) -> HTMLResponse:
    """Render the login page with pre-login CSRF token and optional demo banner."""
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    login_csrf = get_or_create_login_csrf_token(request)
    safe_next = is_safe_redirect_target(next)
    display_error = error or ("Your session expired. Sign in again." if expired else None)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "error": display_error,
            "next_url": safe_next,
            "login_csrf_token": login_csrf,
            "demo_mode": app_settings.DEMO_MODE,
        },
    )


@router.post("/login")
def login_submit(
    request: Request,
    email: str = Form(default=""),
    password: str = Form(default=""),
    next: str = Form(default="/"),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """Authenticate credentials, rotate session, and redirect safely."""
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    expected_csrf = get_or_create_login_csrf_token(request)
    templates = request.app.state.templates
    safe_next = is_safe_redirect_target(next)

    if not csrf_token or not secrets.compare_digest(csrf_token, expected_csrf):
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status_code": 403,
                "title": "Invalid security token",
                "detail": "Your login form expired. Reload /login and try again.",
                "user": None,
                "clients": [],
                "current_client": None,
                "active_nav": "",
            },
            status_code=403,
        )

    try:
        user = authenticate_user(
            db,
            email=email,
            password=password,
            ip=_client_ip(request),
        )
    except AuthRateLimitError as exc:
        new_csrf = get_or_create_login_csrf_token(request)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": str(exc),
                "next_url": safe_next,
                "login_csrf_token": new_csrf,
                "demo_mode": app_settings.DEMO_MODE,
            },
            status_code=429,
        )

    if user is None:
        new_csrf = get_or_create_login_csrf_token(request)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Email or password is incorrect",
                "next_url": safe_next,
                "login_csrf_token": new_csrf,
                "demo_mode": app_settings.DEMO_MODE,
            },
            status_code=401,
        )

    rotate_session_for_user(request, user)
    if user.must_change_password:
        return RedirectResponse(url="/account/password", status_code=303)
    return RedirectResponse(url=safe_next, status_code=303)


@router.post("/login/demo")
def login_demo_submit(
    request: Request,
    account: str = Form(default="admin"),
    next: str = Form(default="/"),
    csrf_token: str = Form(default=""),
    db: Session = Depends(get_db),
) -> Response:
    """One-click demo sign-in enabled ONLY when DEMO_MODE=true."""
    app_settings: Settings = getattr(request.app.state, "settings", get_settings())
    templates = request.app.state.templates
    if not app_settings.DEMO_MODE:
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status_code": 404,
                "title": "Not found",
                "detail": "Demo login is disabled when DEMO_MODE is false.",
                "user": None,
                "clients": [],
                "current_client": None,
                "active_nav": "",
            },
            status_code=404,
        )

    expected_csrf = get_or_create_login_csrf_token(request)
    safe_next = is_safe_redirect_target(next)
    if not csrf_token or not secrets.compare_digest(csrf_token, expected_csrf):
        return templates.TemplateResponse(
            request=request,
            name="error.html",
            context={
                "status_code": 403,
                "title": "Invalid security token",
                "detail": "Your login form expired. Reload /login and try again.",
                "user": None,
                "clients": [],
                "current_client": None,
                "active_nav": "",
            },
            status_code=403,
        )

    admin_email = (os.getenv("SEED_ADMIN_EMAIL") or "admin@demo.local").strip().lower()
    admin_pw = os.getenv("SEED_ADMIN_PASSWORD") or "DemoAdmin#2026"
    staff_pw = os.getenv("SEED_STAFF_PASSWORD") or "DemoStaff#2026"
    demo_accounts = {
        "admin": (admin_email, admin_pw),
        "staff_west": ("staff.west@demo.local", staff_pw),
        "staff_south": ("staff.south@demo.local", staff_pw),
    }
    if account not in demo_accounts:
        return RedirectResponse(url="/login", status_code=303)

    email, password = demo_accounts[account]
    user = authenticate_user(db, email=email, password=password, ip=_client_ip(request))
    if user is None:
        new_csrf = get_or_create_login_csrf_token(request)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": "Demo account not seeded or inactive. Run 'python -m app.cli seed'.",
                "next_url": safe_next,
                "login_csrf_token": new_csrf,
                "demo_mode": app_settings.DEMO_MODE,
            },
            status_code=401,
        )

    rotate_session_for_user(request, user)
    if user.must_change_password:
        return RedirectResponse(url="/account/password", status_code=303)
    return RedirectResponse(url=safe_next, status_code=303)


@router.post("/logout")
def logout_submit(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RedirectResponse:
    """Log out the current user, audit the logout, and clear the session cookie."""
    record_logout(db, user)
    clear_session(request)
    return RedirectResponse(url="/login", status_code=303)


@router.get("/account/password", response_class=HTMLResponse)
def change_password_page(
    request: Request,
    saved: int = 0,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render the self-service password change page."""
    clients = get_accessible_clients(db, user)
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="account_password.html",
        context={
            "user": user,
            "clients": clients,
            "current_client": clients[0] if clients else None,
            "saved": bool(saved),
            "error": None,
            "active_nav": "password",
        },
    )


@router.post("/account/password", response_class=HTMLResponse)
def change_password_submit(
    request: Request,
    current_password: str = Form(default=""),
    new_password: str = Form(default=""),
    confirm_password: str = Form(default=""),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Change current user's password and rotate session_version."""
    clients = get_accessible_clients(db, user)
    templates = request.app.state.templates

    if new_password != confirm_password:
        return templates.TemplateResponse(
            request=request,
            name="account_password.html",
            context={
                "user": user,
                "clients": clients,
                "current_client": clients[0] if clients else None,
                "saved": False,
                "error": "New password and confirmation do not match.",
                "active_nav": "password",
            },
            status_code=400,
        )

    try:
        updated = change_own_password(
            db,
            user,
            current_password=current_password,
            new_password=new_password,
        )
    except PasswordPolicyError as exc:
        return templates.TemplateResponse(
            request=request,
            name="account_password.html",
            context={
                "user": user,
                "clients": clients,
                "current_client": clients[0] if clients else None,
                "saved": False,
                "error": str(exc),
                "active_nav": "password",
            },
            status_code=400,
        )

    rotate_session_for_user(request, updated)
    return RedirectResponse(url="/account/password?saved=1", status_code=303)


def _render_admin_users(
    request: Request,
    db: Session,
    admin_user: User,
    *,
    flash_msg: str | None = None,
    error_msg: str | None = None,
    temp_password_notice: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """Render the admin user management page."""
    users = list_users_with_clients(db)
    all_clients = list(db.scalars(select(Client).order_by(Client.name.asc())).all())
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="admin_users.html",
        context={
            "user": admin_user,
            "clients": all_clients,
            "current_client": all_clients[0] if all_clients else None,
            "managed_users": users,
            "all_clients": all_clients,
            "flash_msg": flash_msg,
            "error_msg": error_msg,
            "temp_password_notice": temp_password_notice,
            "active_nav": "admin_users",
        },
        status_code=status_code,
    )


@router.get("/admin/users", response_class=HTMLResponse)
def admin_users_page(
    request: Request,
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
) -> HTMLResponse:
    """List users, roles, and client assignments (admin only)."""
    return _render_admin_users(request, db, admin_user)


@router.post("/admin/users", response_class=HTMLResponse)
def admin_create_user_route(
    request: Request,
    email: str = Form(default=""),
    full_name: str = Form(default=""),
    role: str = Form(default="staff"),
    temporary_password: str = Form(default=""),
    client_ids: list[int] = Form(default=[]),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
) -> HTMLResponse:
    """Create a user with temporary password and client assignments (admin only)."""
    try:
        role_enum = UserRole(role)
    except ValueError:
        return _render_admin_users(
            request,
            db,
            admin_user,
            error_msg=f"Invalid role '{role}': expected 'admin' or 'staff'.",
            status_code=400,
        )

    try:
        created = create_user_account(
            db,
            actor=admin_user,
            email=email,
            full_name=full_name,
            role=role_enum,
            temporary_password=temporary_password,
            client_ids=client_ids,
        )
    except (AuthServiceError, PasswordPolicyError) as exc:
        return _render_admin_users(
            request, db, admin_user, error_msg=str(exc), status_code=400
        )

    return _render_admin_users(
        request,
        db,
        admin_user,
        flash_msg=f"Created user {created.email}.",
        temp_password_notice=(
            f"Temporary password for {created.email} (shown once): {temporary_password}"
        ),
    )


@router.post("/admin/users/{user_id}/update", response_class=HTMLResponse)
def admin_update_user_route(
    request: Request,
    user_id: int,
    role: str = Form(default="staff"),
    client_ids: list[int] = Form(default=[]),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
) -> HTMLResponse:
    """Update a user's role and assigned clients (admin only)."""
    try:
        role_enum = UserRole(role)
        update_user_clients_and_role(
            db,
            actor=admin_user,
            target_user_id=user_id,
            role=role_enum,
            client_ids=client_ids,
        )
    except (ValueError, AuthServiceError) as exc:
        return _render_admin_users(
            request, db, admin_user, error_msg=str(exc), status_code=400
        )
    return _render_admin_users(request, db, admin_user, flash_msg="Updated user assignments.")


@router.post("/admin/users/{user_id}/toggle-active", response_class=HTMLResponse)
def admin_toggle_active_route(
    request: Request,
    user_id: int,
    is_active: str = Form(default="false"),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
) -> HTMLResponse:
    """Deactivate or reactivate a user account (admin only)."""
    target_state = is_active.strip().lower() == "true"
    try:
        updated = set_user_active_state(
            db,
            actor=admin_user,
            target_user_id=user_id,
            is_active=target_state,
        )
    except AuthServiceError as exc:
        return _render_admin_users(
            request, db, admin_user, error_msg=str(exc), status_code=400
        )
    verb = "Activated" if updated.is_active else "Deactivated"
    return _render_admin_users(request, db, admin_user, flash_msg=f"{verb} {updated.email}.")


@router.post("/admin/users/{user_id}/reset-password", response_class=HTMLResponse)
def admin_reset_password_route(
    request: Request,
    user_id: int,
    temporary_password: str = Form(default=""),
    db: Session = Depends(get_db),
    admin_user: User = Depends(require_admin),
) -> HTMLResponse:
    """Reset a user's password and require change on next login (admin only)."""
    try:
        updated = admin_reset_user_password(
            db,
            actor=admin_user,
            target_user_id=user_id,
            temporary_password=temporary_password,
        )
    except (AuthServiceError, PasswordPolicyError) as exc:
        return _render_admin_users(
            request, db, admin_user, error_msg=str(exc), status_code=400
        )
    return _render_admin_users(
        request,
        db,
        admin_user,
        flash_msg=f"Password reset for {updated.email}.",
        temp_password_notice=(
            f"New temporary password for {updated.email} (shown once): {temporary_password}"
        ),
    )
