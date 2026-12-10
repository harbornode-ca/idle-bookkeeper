from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as service
from ibk.services import statements as statements_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import ValidationError
from ibk.templating import templates

router = APIRouter(prefix="/clients")


def render_clients_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    show_archived: bool = False,
    error: str | None = None,
    form: dict[str, str] | None = None,
    status: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "clients_list.html",
        {
            "clients": service.list_clients(conn, include_archived=show_archived),
            "show_archived": show_archived,
            "archived_count": service.count_archived(conn, "clients"),
            "form": form or {"name": ""},
            "error": error,
        },
        status_code=status,
    )


def render_overview(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    results: list[dict[str, object]] | None = None,
    error: str | None = None,
    rename_error: str | None = None,
    status: int = 200,
) -> Response:
    client = service.get_client(conn, client_id)
    statements = statements_service.list_statements(conn, client_id)
    counts = {
        "ready": sum(1 for s in statements if s.status == statements_service.STATUS_EXTRACTED),
        "processing": sum(
            1 for s in statements if s.status in statements_service.ACTIVE_STATUSES
        ),
        "failed": sum(
            1
            for s in statements
            if s.status in (statements_service.STATUS_FAILED, statements_service.STATUS_NEEDS_REVIEW)
        ),
        "complete": sum(1 for s in statements if s.status == statements_service.STATUS_EXPORTED),
    }
    return templates.TemplateResponse(
        request,
        "client_overview.html",
        {
            "client": client,
            "section": "overview",
            "accounts": service.list_accounts(conn, client_id),
            "expense_count": len(service.list_expense_accounts(conn, client_id)),
            "vendor_count": len(vendors_service.list_vendors(conn, client_id)),
            "statement_counts": counts,
            "max_upload_mb": request.app.state.config.max_upload_mb,
            "results": results or [],
            "error": error,
            "rename_error": rename_error,
        },
        status_code=status,
    )


def render_accounts(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    show_archived: bool = False,
    error: str | None = None,
    error_dialog: str | None = None,
    form: dict[str, str] | None = None,
    status: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "client_accounts.html",
        {
            "client": service.get_client(conn, client_id),
            "accounts": service.list_accounts(conn, client_id, include_archived=show_archived),
            "show_archived": show_archived,
            "archived_count": service.count_archived(conn, "accounts", client_id),
            "account_types": service.ACCOUNT_TYPES,
            "date_input_formats": service.DATE_INPUT_FORMATS,
            "error": error,
            "error_dialog": error_dialog,
            "add_form": form or {
                "name": "",
                "account_type": "Bank",
                "currency": "CAD",
                "last4": "",
                "date_input_format": "auto",
            },
        },
        status_code=status,
    )


def render_expense_accounts(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    show_archived: bool = False,
    error: str | None = None,
    error_dialog: str | None = None,
    form: dict[str, str] | None = None,
    status: int = 200,
) -> Response:
    return templates.TemplateResponse(
        request,
        "client_expense_accounts.html",
        {
            "client": service.get_client(conn, client_id),
            "expense_accounts": service.list_expense_accounts(
                conn, client_id, include_archived=show_archived
            ),
            "show_archived": show_archived,
            "archived_count": service.count_archived(conn, "expense_accounts", client_id),
            "error": error,
            "error_dialog": error_dialog,
            "add_form": form or {"name": ""},
        },
        status_code=status,
    )


def _expense_url(client_id: int, show_archived: str) -> str:
    base = f"/clients/{client_id}/expense-accounts"
    return f"{base}?show_archived=1" if show_archived == "1" else base


@router.get("", response_class=HTMLResponse)
def clients_page(
    request: Request,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return render_clients_page(request, conn, show_archived=show_archived)


@router.post("")
def create_client(
    request: Request,
    name: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        client_id = service.create_client(conn, name)
    except ValidationError as exc:
        return render_clients_page(
            request,
            conn,
            error=str(exc),
            form={"name": name},
            status=400,
        )
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.get("/{client_id}", response_class=HTMLResponse)
def overview_page(
    request: Request,
    client_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return render_overview(request, conn, client_id)


@router.post("/{client_id}/rename")
def rename_client(
    request: Request,
    client_id: int,
    name: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.rename_client(conn, client_id, name)
    except ValidationError as exc:
        return render_overview(request, conn, client_id, rename_error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}", status_code=303)


@router.post("/{client_id}/archive")
def archive_client(
    client_id: int,
    show_archived: str = Form(""),
    origin: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.set_client_archived(conn, client_id, True)
    return RedirectResponse(_list_url(show_archived), status_code=303)


@router.post("/{client_id}/restore")
def restore_client(
    request: Request,
    client_id: int,
    show_archived: str = Form(""),
    origin: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.set_client_archived(conn, client_id, False)
    except ValidationError as exc:
        if origin == "client":
            return render_overview(request, conn, client_id, error=str(exc), status=400)
        return render_clients_page(request, conn, show_archived=True, error=str(exc), status=400)
    return RedirectResponse(_after_toggle(client_id, show_archived, origin), status_code=303)


def _after_toggle(client_id: int, show_archived: str, origin: str) -> str:
    if origin == "client":
        return f"/clients/{client_id}"
    return _list_url(show_archived)


def _list_url(show_archived: str) -> str:
    return "/?show_archived=1" if show_archived == "1" else "/"


@router.get("/{client_id}/accounts", response_class=HTMLResponse)
def accounts_page(
    request: Request,
    client_id: int,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return render_accounts(request, conn, client_id, show_archived=show_archived)


@router.post("/{client_id}/accounts")
def create_account(
    request: Request,
    client_id: int,
    name: str = Form(""),
    account_type: str = Form("Bank"),
    currency: str = Form("CAD"),
    last4: str = Form(""),
    date_input_format: str = Form("auto"),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.create_account(
            conn, client_id, name, account_type, currency, last4, date_input_format
        )
    except ValidationError as exc:
        return render_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog="add-account",
            form={
                "name": name,
                "account_type": account_type,
                "currency": currency,
                "last4": last4,
                "date_input_format": date_input_format,
            },
            status=400,
        )
    return RedirectResponse(_accounts_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/accounts/{account_id}")
def update_account(
    request: Request,
    client_id: int,
    account_id: int,
    name: str = Form(""),
    account_type: str = Form("Bank"),
    currency: str = Form("CAD"),
    last4: str = Form(""),
    date_input_format: str = Form("auto"),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.update_account(
            conn, client_id, account_id, name, account_type, currency, last4, date_input_format
        )
    except ValidationError as exc:
        return render_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"edit-account-{account_id}",
            status=400,
        )
    return RedirectResponse(_accounts_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/accounts/{account_id}/archive")
def archive_account(
    client_id: int,
    account_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.set_account_archived(conn, client_id, account_id, True)
    return RedirectResponse(_accounts_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/accounts/{account_id}/restore")
def restore_account(
    request: Request,
    client_id: int,
    account_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.set_account_archived(conn, client_id, account_id, False)
    except ValidationError as exc:
        return render_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            status=400,
        )
    return RedirectResponse(_accounts_url(client_id, show_archived), status_code=303)


def _accounts_url(client_id: int, show_archived: str) -> str:
    base = f"/clients/{client_id}/accounts"
    return f"{base}?show_archived=1" if show_archived == "1" else base


@router.get("/{client_id}/expense-accounts", response_class=HTMLResponse)
def expense_accounts_page(
    request: Request,
    client_id: int,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return render_expense_accounts(request, conn, client_id, show_archived=show_archived)


@router.post("/{client_id}/expense-accounts")
def create_expense_account(
    request: Request,
    client_id: int,
    name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.create_expense_account(conn, client_id, name)
    except ValidationError as exc:
        return render_expense_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog="add-expense",
            form={"name": name},
            status=400,
        )
    return RedirectResponse(_expense_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/expense-accounts/{expense_account_id}")
def update_expense_account(
    request: Request,
    client_id: int,
    expense_account_id: int,
    name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.update_expense_account(conn, client_id, expense_account_id, name)
    except ValidationError as exc:
        return render_expense_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"edit-expense-{expense_account_id}",
            status=400,
        )
    return RedirectResponse(_expense_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/expense-accounts/{expense_account_id}/archive")
def archive_expense_account(
    client_id: int,
    expense_account_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.set_expense_account_archived(conn, client_id, expense_account_id, True)
    return RedirectResponse(_expense_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/expense-accounts/{expense_account_id}/restore")
def restore_expense_account(
    request: Request,
    client_id: int,
    expense_account_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.set_expense_account_archived(conn, client_id, expense_account_id, False)
    except ValidationError as exc:
        return render_expense_accounts(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            status=400,
        )
    return RedirectResponse(_expense_url(client_id, show_archived), status_code=303)
