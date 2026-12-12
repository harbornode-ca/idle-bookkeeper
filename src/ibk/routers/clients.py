from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as service
from ibk.services import customers as customers_service
from ibk.services import matching as matching_service
from ibk.services import transaction_lists as lists_service
from ibk.services import statements as statements_service
from ibk.services import taxes as taxes_service
from ibk.services import vendors as vendors_service
from ibk.services.clients import ValidationError
from ibk.services.quickbooks import quickbooks as qb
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
            "customer_count": len(customers_service.list_customers(conn, client_id)),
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
    accounts = service.list_accounts(conn, client_id, include_archived=show_archived)
    qb_view = qb.link_view(
        conn, request.app.state.config.upload_dir, client_id, "account",
        [a.id for a in accounts],
    )
    return templates.TemplateResponse(
        request,
        "client_accounts.html",
        {
            "client": service.get_client(conn, client_id),
            "accounts": accounts,
            "show_archived": show_archived,
            "archived_count": service.count_archived(conn, "accounts", client_id),
            "account_types": service.ACCOUNT_TYPES,
            "date_input_formats": service.DATE_INPUT_FORMATS,
            "error": error,
            "error_dialog": error_dialog,
            "qb_links": qb_view["links"],
            "qb_options": qb_view["options"],
            "qb_imported": qb_view["imported"],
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
    expense_accounts = service.list_expense_accounts(
        conn, client_id, include_archived=show_archived
    )
    qb_view = qb.link_view(
        conn, request.app.state.config.upload_dir, client_id, "expense_account",
        [e.id for e in expense_accounts],
    )
    return templates.TemplateResponse(
        request,
        "client_expense_accounts.html",
        {
            "client": service.get_client(conn, client_id),
            "expense_accounts": expense_accounts,
            "show_archived": show_archived,
            "archived_count": service.count_archived(conn, "expense_accounts", client_id),
            "error": error,
            "error_dialog": error_dialog,
            "add_form": form or {"name": ""},
            "qb_links": qb_view["links"],
            "qb_options": qb_view["options"],
            "qb_imported": qb_view["imported"],
        },
        status_code=status,
    )


def _expense_url(client_id: int, show_archived: str) -> str:
    base = f"/clients/{client_id}/expense-accounts"
    return f"{base}?show_archived=1" if show_archived == "1" else base


def render_statement_settings(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    *,
    show_archived: bool = False,
    error: str | None = None,
    error_dialog: str | None = None,
    payment_keyword_form: dict[str, str] | None = None,
    return_keyword_form: dict[str, str] | None = None,
    deposit_keyword_form: dict[str, str] | None = None,
    receivable_keyword_form: dict[str, str] | None = None,
    hst_add_form: dict[str, str] | None = None,
    pst_add_form: dict[str, str] | None = None,
    status: int = 200,
) -> Response:
    all_taxes = taxes_service.list_taxes(conn, client_id, include_archived=True)
    deposit_types = lists_service.list_items(
        conn, client_id, "deposit_type", include_archived=show_archived
    )
    payment_methods = lists_service.list_items(
        conn, client_id, "payment_method", include_archived=show_archived
    )
    all_deposit_types = lists_service.list_items(
        conn, client_id, "deposit_type", include_archived=True
    )
    all_payment_methods = lists_service.list_items(
        conn, client_id, "payment_method", include_archived=True
    )
    return templates.TemplateResponse(
        request,
        "statement_settings.html",
        {
            "client": service.get_client(conn, client_id),
            "payment_keywords": matching_service.list_keywords(conn, client_id),
            "return_keywords": matching_service.list_return_keywords(conn, client_id),
            "deposit_keywords": matching_service.list_deposit_keywords(conn, client_id),
            "receivable_keywords": matching_service.list_receivable_keywords(
                conn, client_id
            ),
            "deposit_types": deposit_types,
            "payment_methods": payment_methods,
            "deposit_type_keywords": {
                item.id: lists_service.list_item_keywords(conn, client_id, "deposit_type", item.id)
                for item in deposit_types
            },
            "payment_method_keywords": {
                item.id: lists_service.list_item_keywords(
                    conn, client_id, "payment_method", item.id
                )
                for item in payment_methods
            },
            "archived_deposit_type_count": sum(1 for i in all_deposit_types if i.archived),
            "archived_payment_method_count": sum(1 for i in all_payment_methods if i.archived),
            "hst_gst_taxes": taxes_service.list_taxes(
                conn, client_id, kind="hst_gst", include_archived=show_archived
            ),
            "pst_taxes": taxes_service.list_taxes(
                conn, client_id, kind="pst", include_archived=show_archived
            ),
            "archived_hst_count": sum(
                1 for tax in all_taxes if tax.kind == "hst_gst" and tax.archived
            ),
            "archived_pst_count": sum(
                1 for tax in all_taxes if tax.kind == "pst" and tax.archived
            ),
            "show_archived": show_archived,
            "error": error,
            "error_dialog": error_dialog,
            "payment_keyword_form": payment_keyword_form or {"keyword": ""},
            "return_keyword_form": return_keyword_form or {"keyword": ""},
            "deposit_keyword_form": deposit_keyword_form or {"keyword": ""},
            "receivable_keyword_form": receivable_keyword_form or {"keyword": ""},
            "hst_add_form": hst_add_form or {"name": "", "rate_percent": ""},
            "pst_add_form": pst_add_form or {"name": "", "rate_percent": ""},
        },
        status_code=status,
    )


def _settings_url(client_id: int, show_archived: str = "") -> str:
    base = f"/clients/{client_id}/statement-settings"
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
    qb_name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    upload_dir = request.app.state.config.upload_dir
    try:
        qb.check_entity_link(conn, upload_dir, client_id, "account", account_id, qb_name)
        service.update_account(
            conn, client_id, account_id, name, account_type, currency, last4, date_input_format
        )
        qb.set_entity_link(conn, upload_dir, client_id, "account", account_id, qb_name)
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
    qb_name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    upload_dir = request.app.state.config.upload_dir
    try:
        qb.check_entity_link(conn, upload_dir, client_id, "expense_account", expense_account_id, qb_name)
        service.update_expense_account(conn, client_id, expense_account_id, name)
        qb.set_entity_link(conn, upload_dir, client_id, "expense_account", expense_account_id, qb_name)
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


@router.get("/{client_id}/statement-settings", response_class=HTMLResponse)
def statement_settings_page(
    request: Request,
    client_id: int,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return render_statement_settings(
        request, conn, client_id, show_archived=show_archived
    )


@router.post("/{client_id}/statement-settings/payment-keywords")
def add_payment_keyword_settings(
    request: Request,
    client_id: int,
    keyword: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        matching_service.add_keyword(conn, client_id, keyword)
    except ValidationError as exc:
        return render_statement_settings(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            payment_keyword_form={"keyword": keyword},
            status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/payment-keywords/{keyword_id}/delete")
def remove_payment_keyword_settings(
    client_id: int,
    keyword_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    matching_service.remove_keyword(conn, client_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/return-keywords")
def add_return_keyword_settings(
    request: Request,
    client_id: int,
    keyword: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        matching_service.add_return_keyword(conn, client_id, keyword)
    except ValidationError as exc:
        return render_statement_settings(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            return_keyword_form={"keyword": keyword},
            status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/return-keywords/{keyword_id}/delete")
def remove_return_keyword_settings(
    client_id: int,
    keyword_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    matching_service.remove_return_keyword(conn, client_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/taxes")
def create_tax_settings(
    request: Request,
    client_id: int,
    kind: str = Form(""),
    name: str = Form(""),
    rate_percent: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    form_values = {"name": name, "rate_percent": rate_percent}
    try:
        taxes_service.create_tax(conn, client_id, kind, name, rate_percent)
    except ValidationError as exc:
        return render_statement_settings(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"add-{kind.replace('_', '-')}-tax"
            if kind in taxes_service.TAX_KINDS
            else None,
            hst_add_form=form_values if kind == "hst_gst" else None,
            pst_add_form=form_values if kind == "pst" else None,
            status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/taxes/{tax_id}")
def update_tax_settings(
    request: Request,
    client_id: int,
    tax_id: int,
    name: str = Form(""),
    rate_percent: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        taxes_service.update_tax(conn, client_id, tax_id, name, rate_percent)
    except ValidationError as exc:
        return render_statement_settings(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"edit-tax-{tax_id}",
            status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/taxes/{tax_id}/archive")
def archive_tax_settings(
    client_id: int,
    tax_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    taxes_service.set_tax_archived(conn, client_id, tax_id, True)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/taxes/{tax_id}/restore")
def restore_tax_settings(
    request: Request,
    client_id: int,
    tax_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        taxes_service.set_tax_archived(conn, client_id, tax_id, False)
    except ValidationError as exc:
        return render_statement_settings(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


def _settings_keyword_add(request, conn, client_id, kind, keyword, show_archived):
    adders = {
        "deposit": matching_service.add_deposit_keyword,
        "receivable": matching_service.add_receivable_keyword,
    }
    form_kwargs = {f"{kind}_keyword_form": {"keyword": keyword}}
    try:
        adders[kind](conn, client_id, keyword)
    except ValidationError as exc:
        return render_statement_settings(
            request, conn, client_id, show_archived=show_archived == "1",
            error=str(exc), status=400, **form_kwargs,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/deposit-keywords")
def add_deposit_keyword_settings(request: Request, client_id: int, keyword: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _settings_keyword_add(request, conn, client_id, "deposit", keyword, show_archived)


@router.post("/{client_id}/statement-settings/deposit-keywords/{keyword_id}/delete")
def remove_deposit_keyword_settings(client_id: int, keyword_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:
    matching_service.remove_deposit_keyword(conn, client_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/receivable-keywords")
def add_receivable_keyword_settings(request: Request, client_id: int, keyword: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _settings_keyword_add(request, conn, client_id, "receivable", keyword, show_archived)


@router.post("/{client_id}/statement-settings/receivable-keywords/{keyword_id}/delete")
def remove_receivable_keyword_settings(client_id: int, keyword_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:
    matching_service.remove_receivable_keyword(conn, client_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


_LIST_PATHS = {"deposit_type": "deposit-types", "payment_method": "payment-methods"}


def _list_create(request, conn, client_id, kind, name, show_archived):
    try:
        lists_service.create_item(conn, client_id, kind, name)
    except ValidationError as exc:
        return render_statement_settings(
            request, conn, client_id, show_archived=show_archived == "1",
            error=str(exc), error_dialog=f"add-{_LIST_PATHS[kind]}", status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


def _list_update(request, conn, client_id, kind, item_id, name, show_archived):
    try:
        lists_service.update_item(conn, client_id, kind, item_id, name)
    except ValidationError as exc:
        return render_statement_settings(
            request, conn, client_id, show_archived=show_archived == "1",
            error=str(exc), error_dialog=f"edit-{kind}-{item_id}", status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


def _list_toggle(conn, client_id, kind, item_id, archived, show_archived, request=None):
    try:
        lists_service.set_item_archived(conn, client_id, kind, item_id, archived)
    except ValidationError as exc:
        if request is not None:
            return render_statement_settings(
                request, conn, client_id, show_archived=show_archived == "1",
                error=str(exc), status=400,
            )
        raise
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/deposit-types")
def create_deposit_type_settings(request: Request, client_id: int, name: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_create(request, conn, client_id, "deposit_type", name, show_archived)


@router.post("/{client_id}/statement-settings/deposit-types/{item_id}")
def update_deposit_type_settings(request: Request, client_id: int, item_id: int, name: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_update(request, conn, client_id, "deposit_type", item_id, name, show_archived)


@router.post("/{client_id}/statement-settings/deposit-types/{item_id}/archive")
def archive_deposit_type_settings(client_id: int, item_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_toggle(conn, client_id, "deposit_type", item_id, True, show_archived)


@router.post("/{client_id}/statement-settings/deposit-types/{item_id}/restore")
def restore_deposit_type_settings(request: Request, client_id: int, item_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_toggle(conn, client_id, "deposit_type", item_id, False, show_archived, request)


@router.post("/{client_id}/statement-settings/payment-methods")
def create_payment_method_settings(request: Request, client_id: int, name: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_create(request, conn, client_id, "payment_method", name, show_archived)


@router.post("/{client_id}/statement-settings/payment-methods/{item_id}")
def update_payment_method_settings(request: Request, client_id: int, item_id: int, name: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_update(request, conn, client_id, "payment_method", item_id, name, show_archived)


@router.post("/{client_id}/statement-settings/payment-methods/{item_id}/archive")
def archive_payment_method_settings(client_id: int, item_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_toggle(conn, client_id, "payment_method", item_id, True, show_archived)


@router.post("/{client_id}/statement-settings/payment-methods/{item_id}/restore")
def restore_payment_method_settings(request: Request, client_id: int, item_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _list_toggle(conn, client_id, "payment_method", item_id, False, show_archived, request)


def _item_keyword_add(request, conn, client_id, kind, item_id, keyword, show_archived):
    try:
        lists_service.add_item_keyword(conn, client_id, kind, item_id, keyword)
    except ValidationError as exc:
        return render_statement_settings(
            request, conn, client_id, show_archived=show_archived == "1",
            error=str(exc), status=400,
        )
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/deposit-types/keywords/add")
def add_deposit_type_keyword(request: Request, client_id: int, item_id: int = Form(...), keyword: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _item_keyword_add(request, conn, client_id, "deposit_type", item_id, keyword, show_archived)


@router.post("/{client_id}/statement-settings/deposit-types/{item_id}/keywords/{keyword_id}/delete")
def remove_deposit_type_keyword(client_id: int, item_id: int, keyword_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:
    lists_service.remove_item_keyword(conn, client_id, "deposit_type", item_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)


@router.post("/{client_id}/statement-settings/payment-methods/keywords/add")
def add_payment_method_keyword(request: Request, client_id: int, item_id: int = Form(...), keyword: str = Form(""), show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> Response:
    return _item_keyword_add(request, conn, client_id, "payment_method", item_id, keyword, show_archived)


@router.post("/{client_id}/statement-settings/payment-methods/{item_id}/keywords/{keyword_id}/delete")
def remove_payment_method_keyword(client_id: int, item_id: int, keyword_id: int, show_archived: str = Form(""), conn: sqlite3.Connection = Depends(get_db)) -> RedirectResponse:
    lists_service.remove_item_keyword(conn, client_id, "payment_method", item_id, keyword_id)
    return RedirectResponse(_settings_url(client_id, show_archived), status_code=303)
