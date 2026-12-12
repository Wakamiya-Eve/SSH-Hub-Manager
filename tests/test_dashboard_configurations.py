"""SH17-01 reads the exact TOML revision. No runtime, keys or SSH required."""

from hashlib import sha256
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from ssh_hub_manager.config import load_config
from ssh_hub_manager.dashboard import app
from ssh_hub_manager.dashboard.service import DashboardService


TOKEN = "test-" + "x" * 32
AUTH = {"Authorization": "Bearer " + TOKEN}
ROOT = "/api/v1/configurations"
HOST = "192.168.0.10:8780"
ORIGIN = "https://" + HOST
PRIVATE = ["/sessions/plain", "/targets", "/targets/lab", "/init-profiles", "/init-profiles/dev"]


@pytest.fixture
def templates(tmp_path):
    path = tmp_path / "hub.toml"
    path.write_text(r'''
[hub]
listen_hosts = ["192.0.2.1", "192.0.2.2"]
[session_backend]
type = "dtach"
[credentials.providers.local]
type = "hub_local"
options = { private_option = "not-for-browser" }
[credentials.providers.agent]
type = "forwarded_agent"
[targets.lab]
host = "lab.example"
port = 2222
user = "tester"
credential_provider = "local"
identity_file = "private.key"
known_hosts_file = "private.trust"
[targets.off]
enabled = false
credential_provider = "local"
[targets.agent]
host = "ssh.example"
user = "tester"
credential_provider = "agent"
[targets.unused]
enabled = false
credential_provider = "local"
[sessions.plain]
target = "lab"
init_profile = "none"
listen_port = 2201
[sessions.work]
target = "lab"
init_profile = "dev"
logging = false
[sessions.stopped]
target = "off"
init_profile = "dev"
[sessions.remote]
target = "agent"
init_profile = "empty"
[init_profiles.dev]
cwd = "~/work"
environment = { TEST = "<img src=x>", EMPTY = "" }
commands = ["echo 1\necho 2", "echo 中文"]
[init_profiles.empty]
cwd = "/opt"
[init_profiles.unused]
''', encoding="utf-8")
    backend = Mock()
    service = DashboardService(load_config(path), backend)
    yield app.create_app(service, TOKEN), path
    assert not backend.mock_calls


def client(application, scheme="https", peer="192.168.7.10"):
    return TestClient(application, base_url=scheme + "://" + HOST,
                      headers=AUTH, client=(peer, 12345))


def test_snapshot_and_all_read_models(templates, monkeypatch):
    application, path = templates
    before = path.read_bytes()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: pytest.fail("unexpected subprocess"))
    with client(application) as http:
        def get(suffix):
            result = http.get(ROOT + suffix, headers={"Origin": ORIGIN})
            assert result.status_code == 200
            assert result.headers["etag"] == '"' + sha256(before).hexdigest() + '"'
            assert result.headers["cache-control"] == "no-store"
            for secret in ("private.key", "private.trust", "not-for-browser", str(path.parent)):
                assert secret not in result.text
            return result.json()

        rows = {item["name"]: item for item in get("/sessions")}
        assert rows["plain"] == dict(name="plain", target="lab", enabled=True, backend="dtach",
                                     listen_port=2201, logging=True, init_profile=None,
                                     target_enabled=True, can_create=True, unavailable_reason=None)
        assert rows["remote"]["unavailable_reason"] == "requires_forwarded_agent"
        assert rows["stopped"]["unavailable_reason"] == "target_disabled"
        assert not rows["stopped"]["target_enabled"]
        assert get("/sessions/plain")["profile"] is None
        assert get("/sessions/remote")["profile"]["commands"] == []
        result = get("/sessions/work")
        assert result["listen_hosts"] == ["192.0.2.1", "192.0.2.2"]
        assert result["session"]["listen_port"] is None and not result["session"]["logging"]
        assert result["target"] == get("/targets/lab") == dict(
            name="lab", enabled=True, host="lab.example", port=2222, user="tester",
            connect_timeout=8, credential_provider="local", provider_kind="hub_local",
            has_identity=True, known_hosts_source="target", strict_host_key_checking=True,
            used_by=["plain", "work"],
        )
        assert result["profile"] == get("/init-profiles/dev") == dict(
            name="dev", cwd="~/work", environment={"TEST": "<img src=x>", "EMPTY": ""},
            commands=["echo 1\necho 2", "echo 中文"], used_by=["work", "stopped"],
        )
        for resource in ("targets", "init-profiles"):
            items = get("/" + resource)
            assert next(row for row in items if row["name"] == "unused")["used_by"] == []
        assert get("/targets/agent")["known_hosts_source"] == "global"
    assert path.read_bytes() == before


def test_http_only_exposes_summary_even_with_forwarded_headers(templates):
    application, _ = templates
    with client(application, "http") as http:
        summary = http.get(ROOT + "/sessions")
        assert summary.status_code == 200
        assert all(s not in summary.text for s in ("lab.example", "tester", "echo", "img", "~/work"))
        for suffix in PRIVATE:
            r = http.get(ROOT + suffix, headers={"X-Forwarded-Proto": "https"})
            assert r.status_code == 403 and r.json() == {"detail": "HTTPS required"}


def test_configuration_auth_origin_and_methods(templates):
    application, _ = templates
    with client(application) as http:
        for suffix in ["/sessions", *PRIVATE]:
            url = ROOT + suffix
            assert http.get(url, headers={"Authorization": ""}).status_code == 401
            assert http.get(url, headers={"Origin": "http://" + HOST}).status_code == 403
            for method in ("POST", "PATCH", "PUT", "DELETE"):
                edit = (method == "PATCH" and suffix in {"/sessions/plain", "/targets/lab"}) or (
                    method == "PUT" and suffix == "/init-profiles/dev")
                edit |= method == "POST" and suffix == "/sessions"
                delete = method == "DELETE" and suffix.count("/") == 2
                assert http.request(method, url).status_code == (428 if delete else 422 if edit else 405)
        for resource in ("sessions", "targets", "init-profiles"):
            assert http.get(ROOT + "/" + resource + "/absent").status_code == 404
    with client(application, peer="192.0.2.10") as http:
        assert http.get(ROOT + "/sessions/plain").status_code == 403


def test_reread_and_fail_closed(templates):
    application, path = templates
    with client(application) as http:
        url = ROOT + "/sessions/plain"
        original = http.get(url)
        path.write_text(path.read_text().replace("lab.example", "new.example"))
        changed = http.get(url)
        assert changed.headers["etag"] != original.headers["etag"]
        assert changed.json()["target"]["host"] == "new.example"
        path.write_text("invalid-private-toml")
        result = http.get(url)
        assert result.status_code == 503 and "private" not in result.text
        path.unlink()
        assert http.get(url).status_code == 503


def test_tls_requires_a_pair_and_never_trusts_proxy_headers(templates, monkeypatch):
    _, path = templates
    run = Mock()
    monkeypatch.setattr(app.uvicorn, "run", run)
    monkeypatch.setattr(DashboardService, "from_config", lambda path: Mock())
    monkeypatch.delenv("SSH_HUB_DASHBOARD_TLS_KEY", raising=False)
    monkeypatch.setenv("SSH_HUB_DASHBOARD_TLS_CERT", "chain.pem")
    with pytest.raises(ValueError):
        app.serve(path, TOKEN)
    run.assert_not_called()
    monkeypatch.setenv("SSH_HUB_DASHBOARD_TLS_CERT", "chain.pem")
    monkeypatch.setenv("SSH_HUB_DASHBOARD_TLS_KEY", "key.pem")
    app.serve(path, TOKEN)
    assert run.call_args.kwargs == dict(host="0.0.0.0", port=8780, workers=1, proxy_headers=False,
                                        access_log=False, ssl_certfile="chain.pem", ssl_keyfile="key.pem")
