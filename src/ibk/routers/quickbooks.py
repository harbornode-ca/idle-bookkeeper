from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as clients_service
from ibk.services import customers as customers_service
from ibk.services import statements as statements_service
from ibk.services import taxes as taxes_service
from ibk.services import transaction_lists as lists_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import ValidationError
from ibk.services.quickbooks import quickbooks as qb
from ibk.templating import templates

router = APIRouter(prefix="/clients/{client_id}/quickbooks")

_ENTITY_LABEL_TABLES = {
    "expense_account": "expense_accounts",
    "account": "accounts",
    "vendor": "vendors",
    "customer": "customers",
    "payment_method": "payment_methods",
    "deposit_type": "deposit_types",
    "tax": "taxes",
}


def _entity_label(conn, kind, entity_id):
    if entity_id is None:
        return ""
    table = _ENTITY_LABEL_TABLES.get(kind)
    if table is None:
        return ""
    row = conn.execute(f"SELECT name FROM {table} WHERE id = ?", (entity_id,)).fetchone()
    return row["name"] if row else ""


def _render_page(request, conn, client_id, *, preview_batch_id=None, error=None, status=200) -> Response:
    config = request.app.state.config
    links = []
    for row in qb.list_links(conn, client_id):
        item = dict(row)
        item["entity_label"] = _entity_label(conn, row["entity_kind"], row["entity_id"])
        links.append(item)
    preview = None
    if preview_batch_id:
        batch = qb.get_import(conn, client_id, preview_batch_id)
        data = qb.import_path(config.upload_dir, batch["stored_path"]).read_bytes()
        preview = qb.build_preview(conn, client_id, data)
        preview["batch_id"] = preview_batch_id
    return templates.TemplateResponse(
        request,
        "quickbooks.html",
        {
            "client": clients_service.get_client(conn, client_id),
            "links": links,
            "date_format": qb.get_date_format(conn, client_id),
            "imports": qb.list_imports(conn, client_id),
            "exports": qb.list_qb_exports(conn, client_id),
            "statements": statements_service.list_statements(conn, client_id),
            "preview": preview,
            "error": error,
            "expense_accounts": clients_service.list_expense_accounts(conn, client_id, include_archived=True),
            "accounts": clients_service.list_accounts(conn, client_id, include_archived=True),
            "vendors": vendors_service.list_vendors(conn, client_id, include_archived=True),
            "customers": customers_service.list_customers(conn, client_id, include_archived=True),
            "payment_methods": lists_service.list_items(conn, client_id, "payment_method", include_archived=True),
            "deposit_types": lists_service.list_items(conn, client_id, "deposit_type", include_archived=True),
            "taxes": taxes_service.list_taxes(conn, client_id, include_archived=True),
        },
        status_code=status,
    )


@router.get("", response_class=HTMLResponse)
def quickbooks_page(request: Request, client_id: int, preview: int = 0, conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _render_page(request, conn, client_id, preview_batch_id=preview or None)


@router.post("/settings")
def save_qb_settings(request: Request, client_id: int, date_format: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    try:
        qb.set_date_format(conn, client_id, date_format)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/quickbooks", status_code=303)


@router.post("/links")
def create_link(request: Request, client_id: int, entity_kind: str = Form(""), entity_id: str = Form(""), qb_name: str = Form(""), qb_type: str = Form(""), qb_number: str = Form(""), role: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    try:
        parsed = int(entity_id) if str(entity_id).strip().isdigit() else None
        qb.upsert_link(conn, client_id, entity_kind, parsed, qb_name, "", qb_type, qb_number, role)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/quickbooks", status_code=303)


@router.post("/links/{link_id}/delete")
def delete_link(client_id: int, link_id: int, conn: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:
    qb.delete_link(conn, client_id, link_id)
    return RedirectResponse(f"/clients/{client_id}/quickbooks", status_code=303)


@router.post("/import")
async def import_qb_file(request: Request, client_id: int, file: UploadFile = File(...), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    data = await file.read()
    try:
        batch_id = qb.store_import(conn, request.app.state.config.upload_dir, client_id, file.filename or "quickbooks.iif", data)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/quickbooks?preview={batch_id}", status_code=303)


@router.post("/imports/{import_id}/apply")
async def apply_qb_import(request: Request, client_id: int, import_id: int, conn: sqlite3.Connection = Depends(get_db)) -> Response:
    form = await request.form()
    specials = {
        role: str(form.get(f"special_{role}", "") or "")
        for role in qb.SPECIAL_ROLES
    }
    try:
        qb.apply_import(
            conn,
            request.app.state.config.upload_dir,
            client_id,
            import_id,
            dict(form),
            specials,
        )
    except ValidationError as exc:
        return _render_page(
            request, conn, client_id, preview_batch_id=import_id, error=str(exc), status=400
        )
    return RedirectResponse(f"/clients/{client_id}/quickbooks", status_code=303)


@router.post("/exports/{statement_id}")
def export_qb_statement(request: Request, client_id: int, statement_id: int, conn: sqlite3.Connection = Depends(get_db)) -> Response:
    config = request.app.state.config
    try:
        record, _warnings = qb.create_qb_export(conn, config.upload_dir, client_id, statement_id)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)
    path = qb.qb_export_path(config.upload_dir, record)
    return FileResponse(path, media_type="text/plain", filename=record["filename"])


@router.get("/exports/{export_id}/download")
def download_qb_export(request: Request, client_id: int, export_id: int, conn: sqlite3.Connection = Depends(get_db)) -> FileResponse:
    record = qb.get_qb_export(conn, client_id, export_id)
    path = qb.qb_export_path(request.app.state.config.upload_dir, record)
    return FileResponse(path, media_type="text/plain", filename=record["filename"])
