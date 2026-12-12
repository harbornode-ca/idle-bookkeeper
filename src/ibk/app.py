from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import sqlite3

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from ibk import __version__
from ibk.config import Config
from ibk.db import connect, migrate
from ibk.deps import get_db
from ibk.routers import clients, customers, quickbooks, statements, vendors
from ibk.routers.clients import render_clients_page
from ibk.services.clients import NotFoundError
from ibk.services.extraction.pipeline import Extractor, make_extractor
from ibk.services.matching import Matcher, make_matcher
from ibk.services.statements import refresh_stored_errors
from ibk.templating import PACKAGE_DIR, templates
from ibk.worker import JobWorker, recover_jobs


def create_app(
    config: Config,
    *,
    start_worker: bool = True,
    extractor: Extractor | None = None,
    matcher: Matcher | None = None,
) -> FastAPI:
    active_extractor = extractor or make_extractor(config)
    active_matcher = matcher or make_matcher(config)
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config.database_dir.mkdir(parents=True, exist_ok=True)
        config.upload_dir.mkdir(parents=True, exist_ok=True)
        connection = connect(config.database_path)
        try:
            migrate(connection)
            recover_jobs(connection)
            refresh_stored_errors(connection)
        finally:
            connection.close()

        worker = JobWorker(config.database_path, config.upload_dir, active_extractor, active_matcher)
        app.state.worker = worker
        if start_worker:
            worker.start()
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="IBK", version=__version__, lifespan=lifespan)
    app.state.config = config
    app.state.matcher = active_matcher
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    app.include_router(clients.router)
    app.include_router(quickbooks.router)
    app.include_router(customers.router)
    app.include_router(vendors.router)
    app.include_router(statements.router)

    @app.get("/", response_class=HTMLResponse)
    def home(
        request: Request,
        show_archived: bool = False,
        conn: sqlite3.Connection = Depends(get_db),
    ) -> Response:
        return render_clients_page(request, conn, show_archived=show_archived)

    @app.get("/health")
    async def health() -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__})

    def error_page(request: Request, status_code: int, message: str) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "error.html",
            {"status_code": status_code, "message": message},
            status_code=status_code,
        )

    @app.exception_handler(404)
    async def not_found(request: Request, exc: Exception) -> HTMLResponse:
        return error_page(request, 404, "Page not found.")

    @app.exception_handler(NotFoundError)
    async def record_not_found(request: Request, exc: NotFoundError) -> HTMLResponse:
        return error_page(request, 404, str(exc))

    return app
