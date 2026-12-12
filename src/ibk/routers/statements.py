from __future__ import annotations

import logging

import sqlite3

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.routers.clients import render_overview
from ibk.services import clients as clients_service
from ibk.services import statements as service
from ibk.services.clients import NotFoundError, ValidationError
from ibk.templating import templates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/clients/{client_id}/statements")


def _render_statements(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    error: str | None = None,
    status: int = 200,
) -> Response:
    statements = service.list_statements(conn, client_id)
    return templates.TemplateResponse(
        request,
        "statements_list.html",
        {
            "client": clients_service.get_client(conn, client_id),
            "section": "statements",
            "statements": statements,
            "polling": any(s.status in service.ACTIVE_STATUSES for s in statements),
            "status_labels": service.STATUS_LABELS,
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
    return _render_statements(request, conn, client_id)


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
        return render_overview(
            request, conn, client_id, error="Choose at least one file to upload.", status=400
        )

    try:
        account = _parse_account_id(account_id)
    except ValidationError as exc:
        return render_overview(request, conn, client_id, error=str(exc), status=400)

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
    return render_overview(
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
        return _render_statements(request, conn, client_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/statements", status_code=303)


def _parse_account_id(value: str) -> int:
    value = value.strip()
    if not value.isdigit():
        raise ValidationError("Choose an account for these statements.")
    return int(value)


def _render_review(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    statement_id: int,
    *,
    view: str = "all",
    error: str | None = None,
    status: int = 200,
) -> Response:
    from ibk.services import exports as exports_service
    from ibk.services import matching as matching_service
    from ibk.services import vendors as vendors_service

    statement = service.get_statement(conn, client_id, statement_id)
    counts = matching_service.review_counts(conn, statement_id)
    transactions = matching_service.list_review_transactions(
        conn, client_id, statement_id, view
    )
    return templates.TemplateResponse(
        request,
        "statement_review.html",
        {
            "client": clients_service.get_client(conn, client_id),
            "statement": statement,
            "transactions": transactions,
            "counts": counts,
            "view": view,
            "vendors": vendors_service.list_vendors(conn, client_id),
            "expense_accounts": clients_service.list_expense_accounts(conn, client_id),
            "hst_gst_taxes": _tax_options(
                conn, client_id, "hst_gst", transactions
            ),
            "pst_taxes": _tax_options(conn, client_id, "pst", transactions),
            "exports": exports_service.list_exports(conn, client_id, statement_id),
            "error": error,
            "status_labels": service.STATUS_LABELS,
        },
        status_code=status,
    )


def _tax_options(conn, client_id, kind, transactions):
    """Active taxes plus any archived tax already assigned to a shown row,
    so an existing assignment is never lost on save."""
    from ibk.services import taxes as taxes_service

    options = taxes_service.list_taxes(conn, client_id, kind=kind)
    known = {tax.id for tax in options}
    column = "hst_gst_tax_id" if kind == "hst_gst" else "pst_tax_id"
    for txn in transactions:
        tax_id = txn[column]
        if tax_id is not None and tax_id not in known:
            options.append(taxes_service.get_tax(conn, client_id, tax_id))
            known.add(tax_id)
    return sorted(options, key=lambda tax: tax.name.lower())


@router.get("/{statement_id}/review", response_class=HTMLResponse)
def review_page(
    request: Request,
    client_id: int,
    statement_id: int,
    view: str = "all",
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_review(request, conn, client_id, statement_id, view=view)


@router.post("/{statement_id}/review")
async def save_review_batch(
    request: Request,
    client_id: int,
    statement_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    from ibk.services import matching as matching_service

    form = await request.form()
    view = str(form.get("view") or "all")
    try:
        for key in list(form.keys()):
            if not (key.startswith("txn_") and key[4:].isdigit()):
                continue
            transaction_id = int(key[4:])
            current = conn.execute(
                "SELECT vendor_id, expense_account_id, hst_gst_tax_id, pst_tax_id "
                "FROM transactions WHERE id = ? AND statement_id = ?",
                (transaction_id, statement_id),
            ).fetchone()
            if current is None:
                continue
            vendor_field = form.get(f"vendor_{transaction_id}")
            expense_field = form.get(f"expense_{transaction_id}")
            hst_field = form.get(f"hst_gst_{transaction_id}")
            pst_field = form.get(f"pst_{transaction_id}")
            vendor_id = (
                current["vendor_id"]
                if vendor_field is None
                else _parse_optional_id(str(vendor_field), "vendor")
            )
            expense_id = (
                current["expense_account_id"]
                if expense_field is None
                else _parse_optional_id(str(expense_field), "expense account")
            )
            hst_tax_id = (
                current["hst_gst_tax_id"]
                if hst_field is None
                else _parse_optional_id(str(hst_field), "HST/GST tax")
            )
            pst_tax_id = (
                current["pst_tax_id"]
                if pst_field is None
                else _parse_optional_id(str(pst_field), "PST tax")
            )
            matching_service.assign_transaction(
                conn,
                client_id,
                statement_id,
                transaction_id,
                vendor_id,
                expense_id,
                form.get(f"included_{transaction_id}") == "1",
                hst_gst_tax_id=hst_tax_id,
                pst_tax_id=pst_tax_id,
            )
    except ValidationError as exc:
        return _render_review(
            request, conn, client_id, statement_id, view=view, error=str(exc), status=400
        )

    try:
        request.app.state.matcher(conn, statement_id)
    except Exception:
        logger.exception("Auto-rematch failed for statement %s", statement_id)

    return RedirectResponse(
        f"/clients/{client_id}/statements/{statement_id}/review?view={view}#review-table",
        status_code=303,
    )


@router.post("/{statement_id}/rematch")
def rematch_statement(
    request: Request,
    client_id: int,
    statement_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    request.app.state.matcher(conn, statement_id)
    return RedirectResponse(
        f"/clients/{client_id}/statements/{statement_id}/review", status_code=303
    )


def _parse_optional_id(value: str, label: str) -> int | None:
    value = (value or "").strip()
    if not value:
        return None
    if not value.isdigit():
        raise ValidationError(f"Choose a valid {label}.")
    return int(value)


@router.post("/{statement_id}/export")
def export_statement(
    request: Request,
    client_id: int,
    statement_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    from ibk.services import exports as exports_service

    config = request.app.state.config
    try:
        record = exports_service.create_export(
            conn, config.upload_dir, client_id, statement_id, config.date_format
        )
    except ValidationError as exc:
        return _render_review(
            request, conn, client_id, statement_id, error=str(exc), status=400
        )
    path = exports_service.export_path(config.upload_dir, record)
    return FileResponse(path, media_type="text/csv", filename=record.filename)


@router.get("/exports/{export_id}/download")
def download_export(
    request: Request,
    client_id: int,
    export_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> FileResponse:
    from ibk.services import exports as exports_service

    record = exports_service.get_export(conn, client_id, export_id)
    path = exports_service.export_path(request.app.state.config.upload_dir, record)
    return FileResponse(path, media_type="text/csv", filename=record.filename)


@router.post("/{statement_id}/review/add-vendor")
def add_vendor_from_review(
    request: Request,
    client_id: int,
    statement_id: int,
    txn_id: str = Form(""),
    view: str = Form("all"),
    name: str = Form(""),
    default_expense_account_id: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    from ibk.services import matching as matching_service
    from ibk.services import vendors as vendors_service

    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        vendor_id = vendors_service.create_vendor(
            conn,
            client_id,
            name,
            _parse_optional_id(default_expense_account_id, "expense account"),
        )
        if parsed_txn is not None:
            _assign_new_entity(
                request, conn, client_id, statement_id, parsed_txn, vendor_id=vendor_id
            )
    except ValidationError as exc:
        return _render_review(
            request, conn, client_id, statement_id, view=view, error=str(exc), status=400
        )
    return _review_redirect(client_id, statement_id, view, parsed_txn)


@router.post("/{statement_id}/review/add-expense")
def add_expense_from_review(
    request: Request,
    client_id: int,
    statement_id: int,
    txn_id: str = Form(""),
    view: str = Form("all"),
    name: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        expense_id = clients_service.create_expense_account(conn, client_id, name)
        if parsed_txn is not None:
            _assign_new_entity(
                request, conn, client_id, statement_id, parsed_txn, expense_id=expense_id
            )
    except ValidationError as exc:
        return _render_review(
            request, conn, client_id, statement_id, view=view, error=str(exc), status=400
        )
    return _review_redirect(client_id, statement_id, view, parsed_txn)


@router.post("/{statement_id}/review/add-tax")
def add_tax_from_review(
    request: Request,
    client_id: int,
    statement_id: int,
    txn_id: str = Form(""),
    view: str = Form("all"),
    kind: str = Form(""),
    name: str = Form(""),
    rate_percent: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    from ibk.services import taxes as taxes_service

    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        tax_id = taxes_service.create_tax(conn, client_id, kind, name, rate_percent)
        if parsed_txn is not None:
            _assign_new_entity(
                request,
                conn,
                client_id,
                statement_id,
                parsed_txn,
                hst_gst_tax_id=tax_id if kind == "hst_gst" else None,
                pst_tax_id=tax_id if kind == "pst" else None,
            )
    except ValidationError as exc:
        return _render_review(
            request, conn, client_id, statement_id, view=view, error=str(exc), status=400
        )
    return _review_redirect(client_id, statement_id, view, parsed_txn)


def _assign_new_entity(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    statement_id: int,
    transaction_id: int,
    vendor_id: int | None = None,
    expense_id: int | None = None,
    hst_gst_tax_id: int | None = None,
    pst_tax_id: int | None = None,
) -> None:
    from ibk.services import matching as matching_service

    current = conn.execute(
        "SELECT vendor_id, expense_account_id, hst_gst_tax_id, pst_tax_id "
        "FROM transactions WHERE id = ? AND statement_id = ?",
        (transaction_id, statement_id),
    ).fetchone()
    if current is None:
        raise NotFoundError("Transaction not found.")
    matching_service.assign_transaction(
        conn,
        client_id,
        statement_id,
        transaction_id,
        vendor_id if vendor_id is not None else current["vendor_id"],
        expense_id if expense_id is not None else current["expense_account_id"],
        True,
        hst_gst_tax_id=(
            hst_gst_tax_id if hst_gst_tax_id is not None else current["hst_gst_tax_id"]
        ),
        pst_tax_id=pst_tax_id if pst_tax_id is not None else current["pst_tax_id"],
    )
    try:
        request.app.state.matcher(conn, statement_id)
    except Exception:
        logger.exception("Auto-rematch failed for statement %s", statement_id)


def _review_redirect(
    client_id: int, statement_id: int, view: str, transaction_id: int | None
) -> RedirectResponse:
    anchor = f"#txn-{transaction_id}" if transaction_id is not None else "#review-table"
    return RedirectResponse(
        f"/clients/{client_id}/statements/{statement_id}/review?view={view}{anchor}",
        status_code=303,
    )
