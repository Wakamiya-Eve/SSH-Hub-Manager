"""LAN-restricted HTTP adapter for DashboardService."""

import ipaddress
import os
import re
import secrets
from pathlib import Path
from urllib.parse import urlsplit

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse

from ..backends import BackendError
from ..config_store import Conflict, StaleRevision
from ..session_log import LogError
from ..gateway import manager
from . import enrollment
from .edits import Delete, Edit, save
from .schemas import (
    GatewayView, Archive, CloseResult, ConfiguredSession, CreateSession, LiveSession, Preview,
    ProfileView, SessionDetail, SessionView, TargetView,
    EditResult, ProfilePut, SessionPatch, TargetPatch, TemplateCreate,
)
from .service import ConfigurationView, DashboardService


_ALLOWED_CLIENT_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "192.168.0.0/24",
        "192.168.7.0/24",
        "10.144.144.0/24",
    )
)
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1"}


def _client_address(request: Request):
    if request.client is None:
        return None
    try:
        address = ipaddress.ip_address(request.client.host)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return address.ipv4_mapped
    return address


def _client_allowed(address) -> bool:
    return address is not None and (
        address.is_loopback
        or (
            address.version == 4
            and any(address in network for network in _ALLOWED_CLIENT_NETWORKS)
        )
    )


def _host_allowed(value: str, *, loopback_client: bool) -> bool:
    try:
        authority = urlsplit("//" + value)
        if (
            authority.netloc != value
            or authority.username is not None
            or authority.password is not None
            or authority.path
            or authority.query
            or authority.fragment
        ):
            return False
        authority.port  # Validate an optional port.
        hostname = authority.hostname
    except ValueError:
        return False

    if hostname is None:
        return False
    if hostname.lower() in _LOOPBACK_HOSTS:
        return loopback_client
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        return False
    return address.version == 4


_STATIC = Path(__file__).with_name("static")
_PUBLIC = {
    "/": ("index.html", "text/html"),
    "/static/style.css": ("style.css", "text/css"),
    "/static/hub.mjs": ("hub.mjs", "text/javascript"),
    "/static/app.mjs": ("app.mjs", "text/javascript"),
    "/static/enrollment.mjs": ("enrollment.mjs", "text/javascript"),
    "/static/editor.mjs": ("editor.mjs", "text/javascript"),
}


def _error(status: int, detail: str) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
    return JSONResponse({"detail": detail}, status_code=status, headers=headers)


def create_app(service: DashboardService, token: str, *, enrollment_networks=()) -> FastAPI:
    if not re.fullmatch(r"[!-~]{32,}", token):
        raise ValueError("set SSH_HUB_DASHBOARD_TOKEN to at least 32 printable non-space ASCII characters")
    expected = ("Bearer " + token).encode("ascii")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        # Trust the direct TCP peer, not forwarded headers. The dashboard is
        # reachable from the approved LAN/VPN subnets and from local loopback.
        client_address = _client_address(request)
        loopback_client = client_address is not None and client_address.is_loopback
        hosts = request.headers.getlist("host")
        origins = request.headers.getlist("origin")
        auth = request.headers.getlist("authorization")
        enrolling = request.scope["path"].startswith("/api/v1/enrollment")
        if not _client_allowed(client_address):
            response = _error(403, "client address not allowed")
        elif len(hosts) != 1 or not _host_allowed(hosts[0], loopback_client=loopback_client):
            response = _error(403, "invalid host")
        elif origins and origins != [request.scope["scheme"] + "://" + hosts[0]]:
            response = _error(403, "invalid origin")
        elif request.method in {"GET", "HEAD"} and request.url.path in _PUBLIC:
            # Only these fixed assets can bootstrap the token form anonymously.
            filename, media_type = _PUBLIC[request.url.path]
            response = FileResponse(_STATIC / filename, media_type=media_type)
        elif len(auth) != 1 or not secrets.compare_digest(auth[0].encode("latin-1"), expected):
            response = _error(401, "management token required")
        elif enrolling and request.scope["scheme"] != "https":
            response = _error(403, "HTTPS required")
        elif enrolling and request.method == "POST" and not origins:
            response = _error(403, "origin required")
        elif enrolling and request.scope["query_string"]:
            response = _error(422, "unexpected query")
        elif (request.scope["path"].startswith("/api/v1/configurations/") and
              request.method not in {"HEAD", "GET"} and request.scope["scheme"] != "https"):
            response = _error(403, "HTTPS required")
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
        return _error(404, "session, configuration or archive not found")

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

    config_root = "/api/v1/configurations"

    def snapshot(response: Response) -> ConfigurationView:
        view = service.configurations()
        response.headers["ETag"] = f'"{view.revision}"'
        return view

    def private_snapshot(request: Request, response: Response) -> ConfigurationView:
        # Enforce at the matched route, before loading sensitive content.
        if request.scope["scheme"] != "https":
            raise HTTPException(status_code=403, detail="HTTPS required")
        return snapshot(response)

    @app.get(config_root + "/gateway", response_model=GatewayView)
    def gateway(view: ConfigurationView = Depends(private_snapshot)):
        try:
            return GatewayView.model_validate(manager.query(view.config))
        except (OSError, ValueError):
            return _error(503, "gateway_unavailable")

    @app.get(config_root + "/sessions", response_model=list[SessionView])
    def templates(view: ConfigurationView = Depends(snapshot)):
        return view.sessions()

    @app.get(config_root + "/sessions/{name}", response_model=SessionDetail)
    def template(name: str, view: ConfigurationView = Depends(private_snapshot)):
        return view.detail(name)

    @app.get(config_root + "/targets", response_model=list[TargetView])
    def targets(view: ConfigurationView = Depends(private_snapshot)):
        return [view.target(name) for name in view.config.targets]

    @app.get(config_root + "/targets/{name}", response_model=TargetView)
    def target(name: str, view: ConfigurationView = Depends(private_snapshot)):
        return view.target(name)

    @app.get(config_root + "/init-profiles", response_model=list[ProfileView])
    def profiles(view: ConfigurationView = Depends(private_snapshot)):
        return [view.profile(name) for name in view.config.init_profiles]

    @app.get(config_root + "/init-profiles/{name}", response_model=ProfileView)
    def profile(name: str, view: ConfigurationView = Depends(private_snapshot)):
        return view.profile(name)

    def requested_version(request):
        versions = request.headers.getlist("if-match")
        if not versions:
            raise HTTPException(status_code=428, detail="version_required")
        if len(versions) != 1 or not re.fullmatch(r'"[a-f0-9]{64}"', versions[0]):
            raise HTTPException(status_code=412, detail="stale_revision")
        return versions[0][1:-1]

    enrollment.register(app, service, requested_version, enrollment_networks)

    def change(request: Request, response: Response, name, body):
        if request.scope["scheme"] != "https":
            return _error(403, "HTTPS required")
        version = requested_version(request)
        try:
            snapshot = service.snapshot()
            if version != snapshot.revision:
                raise StaleRevision
            result = save(service.path or snapshot.config.source_path, version,
                          Edit(name, body, service.backend))
        except StaleRevision:
            return _error(412, "stale_revision")
        except Conflict as exc:
            return _error(409, str(exc))
        except OSError:
            return _error(503, "configuration_unavailable")
        response.headers["ETag"] = f'"{result.snapshot.revision}"'
        response.status_code = 201 if result.mutation.created else 200
        # The TOML commit has already succeeded. Do not turn a failed bind
        # into an ambiguous write error or encourage replaying a creation.
        try:
            report = GatewayView.model_validate(manager.query(
                result.snapshot.config, apply=result.snapshot.revision))
            applied = "partial" if any(r.state == "failed" for r in report.listeners) else "applied"
        except (OSError, ValueError, StaleRevision):
            applied = "unconfirmed"
        response.headers["X-Gateway-Apply"] = applied
        return dict(name=result.mutation.name, actions=result.mutation.actions)

    @app.post(config_root + "/sessions", response_model=EditResult, status_code=201)
    def create_template(request: Request, response: Response, body: TemplateCreate):
        return change(request, response, body.name, body)

    async def empty_body(request: Request):
        if await request.body():
            raise HTTPException(status_code=422, detail="unexpected_body")

    @app.post(config_root + "/gateway/apply", response_model=GatewayView, dependencies=[Depends(empty_body)])
    def apply_gateway(request: Request, view: ConfigurationView = Depends(private_snapshot)):
        version = requested_version(request)
        if version != view.revision:
            return _error(412, "stale_revision")
        try:
            return GatewayView.model_validate(manager.query(view.config, apply=version))
        except StaleRevision:
            return _error(412, "stale_revision")
        except (OSError, ValueError):
            return _error(503, "gateway_unavailable")

    @app.delete(config_root + "/sessions/{name}", response_model=EditResult, dependencies=[Depends(empty_body)])
    def delete_session(request: Request, response: Response, name: str):
        return change(request, response, name, Delete("sessions"))

    @app.delete(config_root + "/targets/{name}", response_model=EditResult, dependencies=[Depends(empty_body)])
    def delete_target(request: Request, response: Response, name: str):
        return change(request, response, name, Delete("targets"))

    @app.delete(config_root + "/init-profiles/{name}", response_model=EditResult, dependencies=[Depends(empty_body)])
    def delete_profile(request: Request, response: Response, name: str):
        return change(request, response, name, Delete("init_profiles"))

    @app.patch(config_root + "/sessions/{name}", response_model=EditResult)
    def edit_session(request: Request, response: Response, name: str, body: SessionPatch):
        return change(request, response, name, body)

    @app.patch(config_root + "/targets/{name}", response_model=EditResult)
    def edit_target(request: Request, response: Response, name: str, body: TargetPatch):
        return change(request, response, name, body)

    @app.put(config_root + "/init-profiles/{name}", response_model=EditResult)
    def put_profile(request: Request, response: Response, name: str, body: ProfilePut):
        return change(request, response, name, body)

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
    cert = os.environ.pop("SSH_HUB_DASHBOARD_TLS_CERT", None)
    key = os.environ.pop("SSH_HUB_DASHBOARD_TLS_KEY", None)
    tls = {}
    if cert is not None or key is not None:
        if not cert or not key:
            raise ValueError("set both SSH_HUB_DASHBOARD_TLS_CERT and SSH_HUB_DASHBOARD_TLS_KEY")
        tls = dict(ssl_certfile=cert, ssl_keyfile=key)
    ranges = os.environ.pop("SSH_HUB_ENROLLMENT_NETWORKS", "")
    networks = tuple(ipaddress.IPv4Network(s.strip()) for s in ranges.split(",") if s.strip())
    app = create_app(DashboardService.from_config(path), token, enrollment_networks=networks)
    uvicorn.run(app, host="0.0.0.0", port=8780, workers=1, proxy_headers=False, access_log=False, **tls)
