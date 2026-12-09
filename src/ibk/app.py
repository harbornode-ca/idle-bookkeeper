from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from ibk import __version__
from ibk.config import Config
from ibk.db import connect, migrate
from ibk.routers import clients, vendors
from ibk.services.clients import NotFoundError
from ibk.templating import PACKAGE_DIR, templates


def create_app(config: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config.database_dir.mkdir(parents=True, exist_ok=True)
        config.upload_dir.mkdir(parents=True, exist_ok=True)
        connection = connect(config.database_path)
        try:
            migrate(connection)
        finally:
            connection.close()
        yield

    app = FastAPI(title="IBK", version=__version__, lifespan=lifespan)
    app.state.config = config
    app.mount("/static", StaticFiles(directory=PACKAGE_DIR / "static"), name="static")
    app.include_router(clients.router)
    app.include_router(vendors.router)

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "home.html", {})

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
