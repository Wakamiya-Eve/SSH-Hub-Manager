"""Optional loopback HTTP adapter for DashboardService."""

import re
import secrets
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from ..backends import BackendError
from ..session_log import LogError
from .schemas import Archive, CloseResult, ConfiguredSession, CreateSession, LiveSession, Preview
from .service import DashboardService


_STATIC = Path(__file__).with_name("static")
_PUBLIC = {
    "/": ("index.html", "text/html"),
    "/static/style.css": ("style.css", "text/css"),
    "/static/hub.mjs": ("hub.mjs", "text/javascript"),
    "/static/app.mjs": ("app.mjs", "text/javascript"),
}


def _error(status: int, detail: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def create_app(service: DashboardService, token: str) -> FastAPI:
    if not re.fullmatch(r"[!-~]{32,}", token):
        raise ValueError("set SSH_HUB_DASHBOARD_TOKEN to at least 32 printable non-space ASCII characters")
    expected = ("Bearer " + token).encode("ascii")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Local tunnel ports may differ from the server port. A browser Origin,
        # when present, must match the actual local authority exactly.
        hosts = request.headers.getlist("host")
        origins = request.headers.getlist("origin")
        auth = request.headers.getlist("authorization")
        if len(hosts) != 1 or not re.fullmatch(r"(127\.0\.0\.1|localhost)(:[0-9]{1,5})?", hosts[0]):
            response = _error(403, "invalid host")
        elif origins and origins != ["http://" + hosts[0]]:
            response = _error(403, "invalid origin")
        elif request.method in {"GET", "HEAD"} and request.url.path in _PUBLIC:
            # Only these fixed assets can bootstrap the token form anonymously.
            filename, media_type = _PUBLIC[request.url.path]
            response = FileResponse(_STATIC / filename, media_type=media_type)
        elif len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin-1"), expected):
            response = _error(401, "management token required")
        else:
            response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
        )
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    # Never return exception strings or rejected request bodies to clients.
    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValueError)
    async def invalid(request, exc):
        return _error(422, "invalid request or unavailable session configuration")

    @app.exception_handler(LookupError)
    @app.exception_handler(FileNotFoundError)
    async def missing(request, exc):
        return _error(404, "session or archive not found")

    @app.exception_handler(BackendError)
    async def conflict(request, exc):
        return _error(409, "runtime operation failed, refresh session state")

    @app.exception_handler(LogError)
    @app.exception_handler(OSError)
    async def unavailable(request, exc):
        return _error(503, "local resource unavailable")

    # Synchronous handlers let FastAPI run blocking dtach and file operations
    # outside the event loop. All lifecycle decisions stay in DashboardService.
    @app.get("/api/v1/sessions", response_model=list[LiveSession])
    def sessions():
        return service.list_sessions()

    @app.get("/api/v1/configured-sessions", response_model=list[ConfiguredSession])
    def configured_sessions():
        return service.list_configured_sessions()

    @app.post("/api/v1/sessions", response_model=LiveSession, status_code=201)
    def create(body: CreateSession):
        return service.create_session(body.configured_session)

    @app.post("/api/v1/sessions/{ref}/detach", response_model=LiveSession)
    def detach(ref: str):
        return service.detach_session(ref)

    @app.post("/api/v1/sessions/{ref}/close", response_model=CloseResult)
    def close(ref: str):
        return service.close_and_archive(ref)

    @app.get("/api/v1/logs", response_model=list[Archive])
    def logs(session_id: str | None = Query(None, pattern=r"^[0-9a-f]{32}$")):
        return service.list_logs(session_id=session_id)

    @app.get("/api/v1/logs/{log_id}", response_model=Preview)
    def read_log(log_id: str):
        return service.read_log(log_id)

    return app


def serve(path: Path, token: str) -> None:
    app = create_app(DashboardService.from_config(path), token)
    uvicorn.run(app, host="127.0.0.1", port=8780, workers=1, proxy_headers=False, access_log=False)
