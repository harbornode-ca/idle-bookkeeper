from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.responses import Response

from ibk.deps import get_db
from ibk.services import clients as clients_service
from ibk.services import customers as service
from ibk.services.clients import ValidationError
from ibk.services.quickbooks import quickbooks as qb
from ibk.templating import templates

router = APIRouter(prefix="/clients/{client_id}/customers")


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
    customers = service.list_customers(conn, client_id, include_archived=show_archived)
    qb_view = qb.link_view(
        conn, request.app.state.config.upload_dir, client_id, "customer", [c.id for c in customers]
    )
    return templates.TemplateResponse(
        request,
        "customers_list.html",
        {
            "client": client,
            "customers": customers,
            "show_archived": show_archived,
            "archived_count": clients_service.count_archived(conn, "customers", client_id),
            "add_form": form or {"name": ""},
            "error": error,
            "error_dialog": error_dialog,
            "qb_links": qb_view["links"],
            "qb_options": qb_view["options"],
            "qb_imported": qb_view["imported"],
        },
        status_code=status,
    )


def _customers_url(client_id: int, show_archived: str) -> str:
    base = f"/clients/{client_id}/customers"
    return f"{base}?show_archived=1" if show_archived == "1" else base


def _render_detail(request, conn, client_id, customer_id, *, error=None, status=200) -> Response:
    client = clients_service.get_client(conn, client_id)
    customer = service.get_customer(conn, client_id, customer_id)
    return templates.TemplateResponse(
        request,
        "customer_detail.html",
        {
            "client": client,
            "customer": customer,
            "aliases": service.list_aliases(conn, client_id, customer_id),
            "error": error,
        },
        status_code=status,
    )


@router.get("", response_class=HTMLResponse)
def customers_page(
    request: Request,
    client_id: int,
    show_archived: bool = False,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_list(request, conn, client_id, show_archived=show_archived)


@router.post("")
def create_customer(
    request: Request,
    client_id: int,
    name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.create_customer(conn, client_id, name)
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog="add-customer",
            form={"name": name},
            status=400,
        )
    return RedirectResponse(_customers_url(client_id, show_archived), status_code=303)


@router.get("/{customer_id}", response_class=HTMLResponse)
def customer_page(
    request: Request,
    client_id: int,
    customer_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    return _render_detail(request, conn, client_id, customer_id)


@router.post("/{customer_id}")
def update_customer(
    request: Request,
    client_id: int,
    customer_id: int,
    name: str = Form(""),
    qb_name: str = Form(""),
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    upload_dir = request.app.state.config.upload_dir
    try:
        qb.check_entity_link(conn, upload_dir, client_id, "customer", customer_id, qb_name)
        service.update_customer(conn, client_id, customer_id, name)
        qb.set_entity_link(conn, upload_dir, client_id, "customer", customer_id, qb_name)
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            error_dialog=f"edit-customer-{customer_id}",
            status=400,
        )
    return RedirectResponse(_customers_url(client_id, show_archived), status_code=303)


@router.post("/{customer_id}/archive")
def archive_customer(
    client_id: int,
    customer_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.set_customer_archived(conn, client_id, customer_id, True)
    return RedirectResponse(_customers_url(client_id, show_archived), status_code=303)


@router.post("/{customer_id}/restore")
def restore_customer(
    request: Request,
    client_id: int,
    customer_id: int,
    show_archived: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.set_customer_archived(conn, client_id, customer_id, False)
    except ValidationError as exc:
        return _render_list(
            request,
            conn,
            client_id,
            show_archived=show_archived == "1",
            error=str(exc),
            status=400,
        )
    return RedirectResponse(_customers_url(client_id, show_archived), status_code=303)


@router.post("/{customer_id}/aliases")
def add_alias(
    request: Request,
    client_id: int,
    customer_id: int,
    alias: str = Form(""),
    conn: sqlite3.Connection = Depends(get_db),
) -> Response:
    try:
        service.add_alias(conn, client_id, customer_id, alias)
    except ValidationError as exc:
        return _render_detail(request, conn, client_id, customer_id, error=str(exc), status=400)
    return RedirectResponse(f"/clients/{client_id}/customers/{customer_id}", status_code=303)


@router.post("/{customer_id}/aliases/{alias_id}/delete")
def remove_alias(
    client_id: int,
    customer_id: int,
    alias_id: int,
    conn: sqlite3.Connection = Depends(get_db),
) -> RedirectResponse:
    service.remove_alias(conn, client_id, customer_id, alias_id)
    return RedirectResponse(f"/clients/{client_id}/customers/{customer_id}", status_code=303)
