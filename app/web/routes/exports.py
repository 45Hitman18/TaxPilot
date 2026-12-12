"""Web routes for export preview, CSV generation, and export history downloads."""

from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from sqlalchemy.orm import Session

from app.db import get_db
from app.exports.csv_export import generate_csv_export, get_export_file, preview_csv_export
from app.exports.tally_xml import TallyExportError, generate_tally_xml_export
from app.models import ExportKind, User
from app.web.auth import get_current_user

router = APIRouter()


def _parse_optional_date(raw: str | None) -> date | None:
    """Parse an optional YYYY-MM-DD form or query parameter."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid date parameter: expected YYYY-MM-DD, got {raw!r}.",
        ) from exc


@router.get("/clients/{client_id}/exports/preview", response_class=HTMLResponse)
def export_preview(
    request: Request,
    client_id: int,
    month: str | None = Query(default=None),
    start_date: str | None = Query(default=None),
    end_date: str | None = Query(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> HTMLResponse:
    """Render HTMX preview showing approved invoice count and total for an export period."""
    templates = request.app.state.templates
    error_message: str | None = None
    preview = None
    try:
        parsed_start = _parse_optional_date(start_date)
        parsed_end = _parse_optional_date(end_date)
        preview = preview_csv_export(
            db,
            user,
            client_id,
            month=month,
            start_date=parsed_start,
            end_date=parsed_end,
        )
    except (ValueError, HTTPException) as exc:
        error_message = exc.detail if isinstance(exc, HTTPException) else str(exc)

    return templates.TemplateResponse(
        request=request,
        name="partials/export_preview.html",
        context={
            "preview": preview,
            "error_message": error_message,
        },
    )


@router.post("/clients/{client_id}/exports")
def create_export(
    request: Request,
    client_id: int,
    kind: str = Form(default="csv_invoices"),
    month: str | None = Form(default=None),
    start_date: str | None = Form(default=None),
    end_date: str | None = Form(default=None),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """Generate an approved-only CSV export, record Export + AuditLog, and stream download."""
    app_settings = getattr(request.app.state, "settings", None)
    parsed_start = _parse_optional_date(start_date)
    parsed_end = _parse_optional_date(end_date)

    if kind == "tally_xml":
        try:
            export_row, _dest_path, xml_bytes = generate_tally_xml_export(
                db,
                user,
                client_id,
                month=month,
                start_date=parsed_start,
                end_date=parsed_end,
                settings=app_settings,
            )
        except (TallyExportError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Response(
            content=xml_bytes,
            media_type="application/xml; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{export_row.file_name}"',
            },
        )

    variant_map = {
        "csv_invoices": "invoices",
        "csv_line_items": "line_items",
    }
    variant = variant_map.get(kind)
    if variant is None:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported export kind '{kind}': expected 'csv_invoices', "
                f"'csv_line_items', or 'tally_xml', got {kind!r}."
            ),
        )

    try:
        export_row, _dest_path, csv_bytes = generate_csv_export(
            db,
            user,
            client_id,
            variant=variant,
            month=month,
            start_date=parsed_start,
            end_date=parsed_end,
            settings=app_settings,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{export_row.file_name}"',
        },
    )


@router.get("/exports/{export_id}/download")
def download_export(
    request: Request,
    export_id: int,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
) -> FileResponse:
    """Re-download a previously generated export file for an authorized client."""
    app_settings = getattr(request.app.state, "settings", None)
    export_row, file_path = get_export_file(db, user, export_id, settings=app_settings)
    if not file_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Export file missing on disk for export_id={export_id}.",
        )
    if export_row.kind == ExportKind.TALLY_XML:
        media_type = "application/xml; charset=utf-8"
    elif export_row.kind == ExportKind.REGISTER_HTML:
        media_type = "text/html; charset=utf-8"
    else:
        media_type = "text/csv; charset=utf-8"
    return FileResponse(
        path=str(file_path),
        media_type=media_type,
        filename=export_row.file_name,
    )
