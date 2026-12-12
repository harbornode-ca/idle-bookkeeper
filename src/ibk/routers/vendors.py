from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as clients_service
from ibk.services import vendors as service
from ibk.services.clients import ValidationError
from ibk.services.quickbooks import quickbooks as qb
from ibk.templating import templates

router = APIRouter(prefix="/clients/{client_id}/vendors")


def _parse_expense_id(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    if not value.isdigit():
        raise ValidationError("Choose a valid expense account.")
    return int(value)


def _render_list(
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
    client = clients_service.get_client(conn, client_id)
    vendors = service.list_vendors(conn, client_id, include_archived=show_archived)
    qb_view = qb.link_view(
        conn, request.app.state.config.upload_dir, client_id, "vendor", [v.id for v in vendors]
    )
    return templates.TemplateResponse(
        request,
        "vendors_list.html",
        {
            "client": client,
            "vendors": vendors,
            "expense_accounts": clients_service.list_expense_accounts(
                conn, client_id, include_archived=True
            ),
            "show_archived": show_archived,
            "archived_count": clients_service.count_archived(conn, "vendors", client_id),
            "add_form": form or {"name": "", "default_expense_account_id": ""},
            "error": error,
            "error_dialog": error_dialog,
            "qb_links": qb_view["links"],
            "qb_options": qb_view["options"],
            "qb_imported": qb_view["imported"],
        },
        status_code=status,
    )


def _vendors_url(client_id: int, show_archived: str) -> str:
    base = f"/clients/{client_id}/vendors"
    return f"{base}?show_archived=1" if show_archived == "1" else base


def _render_detail(
    request: Request,
    conn: sqlite3.Connection,
    client_id: int,
    vendor_id: int,
    *,
    error: str | None = None,
    status: int = 200,
) -> Response:
    client = clients_service.get_client(conn, client_id)
    vendor = service.get_vendor(conn, client_id, vendor_id)
    return templates.TemplateResponse(
        request,
        "vendor_detail.html",
        {
            "client": client,
            "vendor": vendor,
            "aliases": service.list_aliases(conn, client_id, vendor_id),
            "expense_accounts": clients_service.list_expense_accounts(
                conn, client_id, include_archived=True
            ),
            "error": error,
        },
        status_code=status,
    )


@router.get("", response_class=HTMLResponse)
def vendors_page(
    request: Request,
    client_id: int,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_list(request, conn, client_id, show_archived=show_archived)


@router.post("")
def create_vendor(
    request: Request,
    client_id: int,
    name: str = Form(""),
    default_expense_account_id: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        vendor_id = service.create_vendor(
            conn, client_id, name, _parse_expense_id(default_expense_account_id)
        )
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog="add-vendor",
            form={"name": name, "default_expense_account_id": default_expense_account_id},
            status=400,
        )
    return RedirectResponse(_vendors_url(client_id, show_archived), status_code=303)


@router.get("/{vendor_id}", response_class=HTMLResponse)
def vendor_page(
    request: Request,
    client_id: int,
    vendor_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_detail(request, conn, client_id, vendor_id)


@router.post("/{vendor_id}")
def update_vendor(
    request: Request,
    client_id: int,
    vendor_id: int,
    name: str = Form(""),
    default_expense_account_id: str = Form(""),
    qb_name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    upload_dir = request.app.state.config.upload_dir
    try:
        qb.check_entity_link(conn, upload_dir, client_id, "vendor", vendor_id, qb_name)
        service.update_vendor(
            conn,
            client_id,
            vendor_id,
            name,
            _parse_expense_id(default_expense_account_id),
        )
        qb.set_entity_link(conn, upload_dir, client_id, "vendor", vendor_id, qb_name)
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"edit-vendor-{vendor_id}",
            status=400,
        )
    return RedirectResponse(_vendors_url(client_id, show_archived), status_code=303)


@router.post("/{vendor_id}/archive")
def archive_vendor(
    client_id: int,
    vendor_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.set_vendor_archived(conn, client_id, vendor_id, True)
    return RedirectResponse(_vendors_url(client_id, show_archived), status_code=303)


@router.post("/{vendor_id}/restore")
def restore_vendor(
    request: Request,
    client_id: int,
    vendor_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.set_vendor_archived(conn, client_id, vendor_id, False)
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            status=400,
        )
    return RedirectResponse(_vendors_url(client_id, show_archived), status_code=303)


@router.post("/{vendor_id}/aliases")
def add_alias(
    request: Request,
    client_id: int,
    vendor_id: int,
    alias: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.add_alias(conn, client_id, vendor_id, alias)
    except ValidationError as exc:
        return _render_detail(request, conn, client_id, vendor_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/vendors/{vendor_id}", status_code=303)


@router.post("/{vendor_id}/aliases/{alias_id}/delete")
def remove_alias(
    client_id: int,
    vendor_id: int,
    alias_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.remove_alias(conn, client_id, vendor_id, alias_id)
    return RedirectResponse(f"/clients/{client_id}/vendors/{vendor_id}", status_code=303)
