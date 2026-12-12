from __future__ import annotations

import logging

import sqlite3

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.requests import ClientDisconnect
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
    from ibk.services import customers as customers_service
    from ibk.services import exports as exports_service
    from ibk.services.quickbooks import quickbooks as qb_service
    from ibk.services import matching as matching_service
    from ibk.services import transaction_lists as lists_service
    from ibk.services import vendors as vendors_service

    statement = service.get_statement(conn, client_id, statement_id)
    counts = matching_service.review_counts(conn, statement_id)
    raw_transactions = matching_service.list_review_transactions(
        conn, client_id, statement_id, view
    )
    account_row = conn.execute(
        "SELECT account_type FROM accounts WHERE id = ?", (statement.account_id,)
    ).fetchone()
    account_type = account_row["account_type"] if account_row else "Bank"
    transactions = []
    for row in raw_transactions:
        txn = dict(row)
        txn["match_codes"] = matching_service.format_match_codes(row)
        txn["match_codes_by_type"] = {
            t: matching_service.format_match_codes({**row, "txn_type": t})
            for t in matching_service.TXN_TYPES
        }
        txn["allowed_types"] = matching_service.allowed_txn_types(
            account_type, row["direction"]
        )
        transactions.append(txn)
    return templates.TemplateResponse(
        request,
        "statement_review.html",
        {
            "client": clients_service.get_client(conn, client_id),
            "statement": statement,
            "transactions": transactions,
            "counts": counts,
            "view": view,
            "account_type": account_type,
            "vendors": vendors_service.list_vendors(conn, client_id),
            "customers": customers_service.list_customers(conn, client_id),
            "expense_accounts": clients_service.list_expense_accounts(conn, client_id),
            "accounts": clients_service.list_accounts(conn, client_id),
            "deposit_types": _item_options(
                conn, client_id, "deposit_type", transactions, "deposit_type_id"
            ),
            "payment_methods": _item_options(
                conn, client_id, "payment_method", transactions, "payment_method_id"
            ),
            "hst_gst_taxes": _tax_options(
                conn, client_id, "hst_gst", transactions
            ),
            "pst_taxes": _tax_options(conn, client_id, "pst", transactions),
            "exports": exports_service.list_exports(conn, client_id, statement_id),
            "qb_exports": qb_service.list_qb_exports(conn, client_id, statement_id),
            "qb_unlinked": qb_service.unlinked_entities(conn, client_id, statement_id),
            "error": error,
            "status_labels": service.STATUS_LABELS,
        },
        status_code=status,
    )


def _item_options(conn, client_id, kind, transactions, column):
    from ibk.services import transaction_lists as lists_service

    options = lists_service.list_items(conn, client_id, kind)
    known = {item.id for item in options}
    for txn in transactions:
        item_id = txn[column]
        if item_id is not None and item_id not in known:
            options.append(lists_service.get_item(conn, client_id, kind, item_id))
            known.add(item_id)
    return sorted(options, key=lambda item: item.name.lower())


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

    try:
        form = await request.form()
    except ClientDisconnect:
        logger.warning("Client disconnected during review save for statement %s", statement_id)
        return Response(status_code=499)
    view = str(form.get("view") or "all")
    try:
        for key in list(form.keys()):
            if not (key.startswith("txn_") and key[4:].isdigit()):
                continue
            transaction_id = int(key[4:])
            current = conn.execute(
                "SELECT vendor_id, expense_account_id, hst_gst_tax_id, pst_tax_id, "
                "customer_id, payment_method_id, deposit_type_id, from_account_id "
                "FROM transactions WHERE id = ? AND statement_id = ?",
                (transaction_id, statement_id),
            ).fetchone()
            if current is None:
                continue

            def resolved(prefix, label, column):
                field = form.get(f"{prefix}_{transaction_id}")
                if field is None:
                    return current[column]
                return _parse_optional_id(str(field), label)

            type_field = form.get(f"type_{transaction_id}")
            matching_service.assign_transaction(
                conn,
                client_id,
                statement_id,
                transaction_id,
                resolved("vendor", "vendor", "vendor_id"),
                resolved("expense", "expense account", "expense_account_id"),
                txn_type=(
                    matching_service._KEEP
                    if type_field is None
                    else str(type_field)
                ),
                customer_id=resolved("customer", "customer", "customer_id"),
                payment_method_id=resolved(
                    "payment_method", "payment method", "payment_method_id"
                ),
                deposit_type_id=resolved(
                    "deposit_type", "deposit type", "deposit_type_id"
                ),
                from_account_id=resolved(
                    "from_account", "from account", "from_account_id"
                ),
                hst_gst_tax_id=resolved("hst_gst", "HST/GST tax", "hst_gst_tax_id"),
                pst_tax_id=resolved("pst", "PST tax", "pst_tax_id"),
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


@router.post("/{statement_id}/review/add-customer")
def add_customer_from_review(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), name: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import customers as customers_service

    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        customer_id = customers_service.create_customer(conn, client_id, name)
        if parsed_txn is not None:
            _assign_new_entity(request, conn, client_id, statement_id, parsed_txn, customer_id=customer_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed_txn)


@router.post("/{statement_id}/review/add-deposit-type")
def add_deposit_type_from_review(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), name: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import transaction_lists as lists_service

    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        item_id = lists_service.create_item(conn, client_id, "deposit_type", name)
        if parsed_txn is not None:
            _assign_new_entity(request, conn, client_id, statement_id, parsed_txn, deposit_type_id=item_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed_txn)


@router.post("/{statement_id}/review/add-payment-method")
def add_payment_method_from_review(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), name: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import transaction_lists as lists_service

    parsed_txn = _parse_optional_id(txn_id, "transaction")
    try:
        item_id = lists_service.create_item(conn, client_id, "payment_method", name)
        if parsed_txn is not None:
            _assign_new_entity(request, conn, client_id, statement_id, parsed_txn, payment_method_id=item_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed_txn)


def _run_matcher(request, conn, statement_id) -> None:
    try:
        request.app.state.matcher(conn, statement_id)
    except Exception:
        logger.exception("Auto-rematch failed for statement %s", statement_id)


@router.post("/{statement_id}/review/edit-date")
def edit_txn_date(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), full_date: str = Form(""), year: str = Form(""), month: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import matching as matching_service

    parsed = _parse_optional_id(txn_id, "transaction")
    try:
        if parsed is None:
            raise ValidationError("Choose a transaction.")
        matching_service.update_txn_date(conn, client_id, statement_id, parsed, full_date or None, year or None, month or None)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed)


@router.post("/{statement_id}/review/edit-amount")
def edit_txn_amount(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), amount: str = Form(""), direction: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import matching as matching_service

    parsed = _parse_optional_id(txn_id, "transaction")
    try:
        if parsed is None:
            raise ValidationError("Choose a transaction.")
        matching_service.update_txn_amount(conn, client_id, statement_id, parsed, amount, direction or None)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed)


@router.post("/{statement_id}/review/edit-description")
def edit_txn_description(request: Request, client_id: int, statement_id: int, txn_id: str = Form(""), view: str = Form("all"), description: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import matching as matching_service

    parsed = _parse_optional_id(txn_id, "transaction")
    try:
        if parsed is None:
            raise ValidationError("Choose a transaction.")
        matching_service.update_txn_description(conn, client_id, statement_id, parsed, description)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _review_redirect(client_id, statement_id, view, parsed)


def _selected_ids(raw: str) -> list[int]:
    ids = []
    for part in str(raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return ids


def _bulk_redirect(client_id, statement_id, view, ids):
    anchor = f"#txn-{ids[0]}" if ids else "#review-table"
    return RedirectResponse(
        f"/clients/{client_id}/statements/{statement_id}/review?view={view}{anchor}",
        status_code=303,
    )


@router.post("/{statement_id}/review/bulk/date")
def bulk_date(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), full_date: str = Form(""), year: str = Form(""), month: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import matching as matching_service

    ids = _selected_ids(selected_ids)
    try:
        matching_service.bulk_update_txn_dates(conn, client_id, statement_id, ids, full_date or None, year or None, month or None)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _bulk_redirect(client_id, statement_id, view, ids)


@router.post("/{statement_id}/review/bulk/type")
def bulk_type(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), txn_type: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    from ibk.services import matching as matching_service

    ids = _selected_ids(selected_ids)
    try:
        matching_service.bulk_set_txn_type(conn, client_id, statement_id, ids, txn_type)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _bulk_redirect(client_id, statement_id, view, ids)


def _bulk_tax(request, conn, client_id, statement_id, kind, selected_ids, tax_id_field, view):
    from ibk.services import matching as matching_service

    ids = _selected_ids(selected_ids)
    try:
        tax_id = _parse_optional_id(tax_id_field, "tax")
        matching_service.bulk_set_tax(conn, client_id, statement_id, ids, kind, tax_id)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _bulk_redirect(client_id, statement_id, view, ids)


@router.post("/{statement_id}/review/bulk/set-hst-gst")
def bulk_set_hst(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), tax_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_tax(request, conn, client_id, statement_id, "hst_gst", selected_ids, tax_id, view)


@router.post("/{statement_id}/review/bulk/set-pst")
def bulk_set_pst(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), tax_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_tax(request, conn, client_id, statement_id, "pst", selected_ids, tax_id, view)


def _bulk_assign(request, conn, client_id, statement_id, field, selected_ids, value_field, view):
    from ibk.services import matching as matching_service

    ids = _selected_ids(selected_ids)
    try:
        value_id = _parse_optional_id(value_field, field)
        matching_service.bulk_assign_field(conn, client_id, statement_id, ids, field, value_id)
        _run_matcher(request, conn, statement_id)
    except ValidationError as exc:
        return _render_review(request, conn, client_id, statement_id, view=view, error=str(exc), status=400)
    return _bulk_redirect(client_id, statement_id, view, ids)


@router.post("/{statement_id}/review/bulk/vendor")
def bulk_vendor(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), vendor_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_assign(request, conn, client_id, statement_id, "vendor", selected_ids, vendor_id, view)


@router.post("/{statement_id}/review/bulk/expense")
def bulk_expense(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), expense_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_assign(request, conn, client_id, statement_id, "expense", selected_ids, expense_id, view)


@router.post("/{statement_id}/review/bulk/customer")
def bulk_customer(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), customer_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_assign(request, conn, client_id, statement_id, "customer", selected_ids, customer_id, view)


@router.post("/{statement_id}/review/bulk/payment-method")
def bulk_payment_method(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), payment_method_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_assign(request, conn, client_id, statement_id, "payment_method", selected_ids, payment_method_id, view)


@router.post("/{statement_id}/review/bulk/from-account")
def bulk_from_account(request: Request, client_id: int, statement_id: int, selected_ids: str = Form(""), view: str = Form("all"), from_account_id: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _bulk_assign(request, conn, client_id, statement_id, "from_account", selected_ids, from_account_id, view)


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
    customer_id: int | None = None,
    payment_method_id: int | None = None,
    deposit_type_id: int | None = None,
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
        hst_gst_tax_id=(
            hst_gst_tax_id if hst_gst_tax_id is not None else current["hst_gst_tax_id"]
        ),
        pst_tax_id=pst_tax_id if pst_tax_id is not None else current["pst_tax_id"],
        customer_id=customer_id if customer_id is not None else matching_service._KEEP,
        payment_method_id=payment_method_id
        if payment_method_id is not None
        else matching_service._KEEP,
        deposit_type_id=deposit_type_id
        if deposit_type_id is not None
        else matching_service._KEEP,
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
