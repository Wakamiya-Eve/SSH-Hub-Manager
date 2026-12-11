"""Exercise the HTTP boundary with real DashboardService and isolated runtime state."""

import os
from dataclasses import replace
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi", reason="install the dashboard extra for HTTP tests")
from fastapi.testclient import TestClient

from ssh_hub_manager.backends import BackendError, SessionState
from ssh_hub_manager.cli import main
from ssh_hub_manager.dashboard import app
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.session_log import LogError, LogSpec, new_instance, rotate, write_chunk


TOKEN = "test-only-" + "a" * 32
AUTH = {"Authorization": "Bearer " + TOKEN}
BASE = "http://127.0.0.1:8780"
API = "/api/v1"


@pytest.fixture
def service(configured):
    config = configured[1]
    session = replace(config.sessions["test-default"], backend="dtach", listen_port=2201)
    config = replace(config, sessions={session.name: session},
                     session_backend=replace(config.session_backend, kind="dtach", command="dtach"))
    backend = Mock()
    live = {}

    def create(name, launch, *, log_spec):
        live[name] = SessionState(name, 0)
        return True

    def terminate(name, *, before_stop):
        before_stop()
        del live[name]

    backend.coordinator.ensure_session.side_effect = create
    backend.health.side_effect = live.get
    backend.list_sessions.side_effect = lambda: tuple(live.values())
    backend.detach.side_effect = lambda name: live.update({name: SessionState(name, 0)})
    backend.terminate.side_effect = terminate
    backend.output_tap.active_id.return_value = None
    return DashboardService(config, backend)


@pytest.fixture
def client(service):
    with TestClient(app.create_app(service, TOKEN), base_url=BASE, headers=AUTH,
                    client=("127.0.0.1", 12345)) as http:
        yield http


def test_session_lifecycle_and_partial_close(client, service):
    assert client.get(API + "/sessions").json() == []
    template, = client.get(API + "/configured-sessions").json()
    assert template["can_create"]
    response = client.post(API + "/sessions", json={"configured_session": template["configured_session"]},
                           headers={"Origin": BASE})
    assert response.status_code == 201
    row = response.json()
    assert row["attached_clients"] == 0 and row["resume_username"].endswith("+" + row["session_id"])
    assert client.get(API + "/sessions").json() == [row]
    path = API + "/sessions/" + row["session_ref"]
    assert client.post(path + "/detach").json() == row
    service.backend.detach.assert_called_once_with(row["runtime_name"])
    # No recorder exists in this fixture. Preserve both facts for the UI.
    response = client.post(path + "/close")
    assert response.status_code == 200
    assert response.json() == dict(session_ref=row["session_ref"], runtime_closed=True,
                                   archive_status="failed", archived_txt_count=None)
    assert client.post(path + "/close").status_code == 404
    assert client.get(API + "/sessions").json() == []


def test_archived_text_after_close_and_pruning(client, service):
    row = client.post(API + "/sessions", json={"configured_session": "test-default"}).json()
    spec = LogSpec(service.config.hub.log_dir, service.config.log_settings)
    directory = new_instance(spec, row["runtime_name"])
    write_chunk(directory, "中文 <script>alert(1)</script>\n".encode(), spec.settings)
    raw = rotate(directory)
    status = directory / "status"
    status.write_text("closed\n")
    status.chmod(0o600)
    service.backend.output_tap.active_id.side_effect = [directory.name, directory.name, None]
    result = client.post(API + "/sessions/" + row["session_ref"] + "/close").json()
    assert result["archive_status"] == "complete" and result["archived_txt_count"] == 1
    logs = API + "/logs"
    assert client.get(logs, params={"session_id": "f" * 32}).json() == []
    entry, = client.get(logs, params={"session_id": row["session_id"]}).json()
    assert entry["session_ref"] == row["session_ref"]
    path = logs + "/" + entry["log_id"]
    response = client.get(path)
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "中文 <script>" in response.json()["text"]
    assert not response.json()["truncated"]
    assert str(spec.root) not in response.text
    raw.with_suffix(".txt").unlink()
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("body", [
    {}, {"configured_session": "test-default", "command": "untrusted"},
    {"configured_session": "../bad"}, {"configured_session": "missing"},
])
def test_reject_invalid_creation(client, service, body):
    response = client.post(API + "/sessions", json=body)
    assert response.status_code == 422 and "untrusted" not in response.text
    service.backend.coordinator.ensure_session.assert_not_called()


def test_only_explicit_actions_and_valid_selectors(client, service):
    assert client.get(API + "/logs?session_id=bad").status_code == 422
    assert client.get(API + "/logs/active.raw").status_code == 422
    assert client.post(API + "/sessions/test-default/close").status_code == 422
    assert client.get(API + "/sessions/test-default+shared/close").status_code == 405
    service.backend.terminate.assert_not_called()


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong"}])
def test_all_routes_require_token_even_on_loopback(service, headers):
    with TestClient(app.create_app(service, TOKEN), base_url=BASE, headers=headers,
                        client=("127.0.0.1", 12345)) as http:
        assert http.get(API + "/logs?token=" + TOKEN).status_code == 401
        response = http.post(API + "/sessions", content=b"invalid json")
        assert response.status_code == 401 and response.headers["www-authenticate"] == "Bearer"
    assert not service.backend.method_calls


@pytest.mark.parametrize("headers", [
    {"Host": "127.0.0.1.evil.test:8780"}, {"Origin": "https://evil.test"},
    {"Origin": "null"}, {"Origin": "http://127.0.0.1:8781"},
])
def test_reject_foreign_hosts_and_origins(client, service, headers):
    result = client.post(API + "/sessions", headers=headers, json={"configured_session": "test-default"})
    assert result.status_code == 403
    assert "access-control-allow-origin" not in result.headers
    service.backend.coordinator.ensure_session.assert_not_called()


def test_local_forwarded_port_and_response_allowlist(client, service, monkeypatch):
    original = service.list_configured_sessions()
    monkeypatch.setattr(service, "list_configured_sessions", lambda: [dict(original[0], private_key="secret")])
    result = client.get(API + "/configured-sessions",
                        headers={"Host": "localhost:18780", "Origin": "http://localhost:18780"})
    assert result.json() == original


@pytest.mark.parametrize(("error", "status"), [
    (BackendError("/private/state"), 409), (LogError("/private/logs"), 503),
    (PermissionError("/private/key"), 503), (FileNotFoundError("/private/gone"), 404),
])
def test_errors_hide_local_details(client, service, error, status):
    service.backend.list_sessions.side_effect = error
    response = client.get(API + "/sessions")
    assert response.status_code == status and "/private" not in response.text


def test_cli_binds_all_ipv4_interfaces_and_removes_token_from_child_environment(service, monkeypatch):
    monkeypatch.setattr(DashboardService, "from_config", lambda path: service)
    run = Mock()
    monkeypatch.setattr(app.uvicorn, "run", run)
    monkeypatch.delenv("SSH_HUB_DASHBOARD_TOKEN", raising=False)
    assert main(["dashboard-serve"]) == 2
    run.assert_not_called()
    monkeypatch.setenv("SSH_HUB_DASHBOARD_TOKEN", TOKEN)
    assert main(["dashboard-serve"]) == 0
    assert "SSH_HUB_DASHBOARD_TOKEN" not in os.environ
    assert run.call_args.kwargs == dict(host="0.0.0.0", port=8780, workers=1,
                                        proxy_headers=False, access_log=False)



@pytest.mark.parametrize("remote_ip", [
    "192.168.0.25",
    "192.168.7.25",
    "10.144.144.25",
])
def test_allowlisted_lan_clients_can_open_dashboard_and_api(service, remote_ip):
    host = "192.168.0.10:8780"
    origin = "http://" + host
    with TestClient(
        app.create_app(service, TOKEN),
        base_url=origin,
        headers=AUTH,
        client=(remote_ip, 12345),
    ) as http:
        assert http.get("/").status_code == 200
        response = http.get(API + "/sessions", headers={"Origin": origin})
        assert response.status_code == 200


@pytest.mark.parametrize("remote_ip", [
    "192.168.1.25",
    "10.144.145.25",
    "10.0.0.25",
    "172.16.0.25",
    "8.8.8.8",
])
def test_clients_outside_allowlist_are_rejected(service, remote_ip):
    host = "192.168.0.10:8780"
    with TestClient(
        app.create_app(service, TOKEN),
        base_url="http://" + host,
        headers=AUTH,
        client=(remote_ip, 12345),
    ) as http:
        assert http.get("/").status_code == 403
        assert http.get(API + "/sessions").status_code == 403
    assert not service.backend.method_calls


def test_lan_clients_must_use_an_ip_literal_host(service):
    with TestClient(
        app.create_app(service, TOKEN),
        base_url="http://192.168.0.10:8780",
        headers=AUTH,
        client=("192.168.0.25", 12345),
    ) as http:
        assert http.get("/", headers={"Host": "armbian.local:8780"}).status_code == 403


def test_bootstrap_assets_only_are_public_on_local_host(service):
    with TestClient(app.create_app(service, TOKEN), base_url=BASE,
                    client=("127.0.0.1", 12345)) as http:
        for path, mime in [("/", "text/html"), ("/static/style.css", "text/css"),
                           ("/static/app.mjs", "text/javascript"), ("/static/hub.mjs", "text/javascript")]:
            response = http.get(path)
            assert response.status_code == 200
            assert response.headers["content-type"].startswith(mime)
            assert TOKEN not in response.text
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert http.get("/", headers={"Host": "other.example"}).status_code == 403
        assert http.get("/static/app.mjs", headers={"Origin": "null"}).status_code == 403
        assert http.post("/").status_code == 401
        for path in ("/static/app.py", "/static/%2e%2e/service.py", API + "/sessions", API + "/logs"):
            assert http.get(path).status_code == 401
        assert http.get("/static/app.py", headers=AUTH).status_code == 404
    assert not service.backend.method_calls
