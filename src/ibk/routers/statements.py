from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as clients_service
from ibk.services import statements as service
from ibk.services.clients import ValidationError
from ibk.templating import templates

router = APIRouter(prefix="/clients/{client_id}/statements")


def _render_page(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    results: list[dict[str, object]] | None = None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    client = clients_service.get_client(conn, client_id)
    statements = service.list_statements(conn, client_id)
    return templates.TemplateResponse(
        request,
        "statements_list.html",
        {
            "client": client,
            "statements": statements,
            "accounts": clients_service.list_accounts(conn, client_id),
            "polling": any(s.status in service.ACTIVE_STATUSES for s in statements),
            "status_labels": service.STATUS_LABELS,
            "max_upload_mb": request.app.state.config.max_upload_mb,
            "results": results or [],
            "error": error,
        },
        status_code=status,
    )


@router.get("", response_class=HTMLResponse)
def statements_page(
    request: Request,
    client_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_page(request, conn, client_id)


@router.get("/table", response_class=HTMLResponse)
def statements_table(
    request: Request,
    client_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    statements = service.list_statements(conn, client_id)
    return templates.TemplateResponse(
        request,
        "_statement_table.html",
        {
            "client": clients_service.get_client(conn, client_id),
            "statements": statements,
            "polling": any(s.status in service.ACTIVE_STATUSES for s in statements),
            "status_labels": service.STATUS_LABELS,
        },
    )


@router.post("")
def upload_statements(
    request: Request,
    client_id: int,
    account_id: str = Form(""),
    files: list[UploadFile] | None = File(None),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    uploads = [upload for upload in (files or []) if upload.filename]
    if not uploads:
        return _render_page(
            request, conn, client_id, error="Choose at least one file to upload.", status=400
        )

    try:
        account = _parse_account_id(account_id)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)

    config = request.app.state.config
    results: list[dict[str, object]] = []
    for upload in uploads:
        try:
            service.save_upload(
                conn,
                config.upload_dir,
                config.max_upload_mb,
                client_id,
                account,
                upload.filename or "",
                upload.file,
            )
            results.append({"name": upload.filename, "ok": True, "message": "Uploaded and queued."})
        except ValidationError as exc:
            results.append({"name": upload.filename, "ok": False, "message": str(exc)})

    saved = any(result["ok"] for result in results)
    return _render_page(
        request,
        conn,
        client_id,
        results=results,
        status=200 if saved else 400,
    )


@router.post("/{statement_id}/retry")
def retry_statement(
    request: Request,
    client_id: int,
    statement_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.retry_statement(conn, client_id, statement_id)
    except ValidationError as exc:
        return _render_page(request, conn, client_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/statements", status_code=303)


def _parse_account_id(value: str) -> int:
    value = value.strip()
    if not value.isdigit():
        raise ValidationError("Choose an account for these statements.")
    return int(value)
