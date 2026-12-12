"""Real HTTPS ASGI routes, disposable TOML, no network logins or service changes."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from ssh_hub_manager.backends import SessionState
from ssh_hub_manager.config import load_config
from ssh_hub_manager.dashboard import app, edits
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id


ROOT = "/api/v1/configurations"
SESSION = ROOT + "/sessions/test-default"
TARGET = ROOT + "/targets/test"
PROFILE = ROOT + "/init-profiles/work"
FIELDS = dict(cwd=None, environment={"LANG": "C", "EMPTY": ""}, commands=["echo 2", "echo a\necho b"])


@pytest.fixture
def site(configured):
    path = configured[0]
    path.write_text(path.read_text().replace('"tmux"', '"dtach"') + '''
listen_port = 2222
init_profile = "work"
[sessions.other]
target = "test"
init_profile = "work"
[init_profiles.work]
cwd = "/old"
commands = []
[init_profiles.work.environment]
OLD = "gone"
''')
    path.chmod(0o600)
    backend = Mock()
    backend.list_sessions.return_value = []
    service = DashboardService(load_config(path), backend, path=path)
    token = "test-" + "b" * 32
    with TestClient(app.create_app(service, token), base_url="https://127.0.0.1:8780",
                    client=("127.0.0.1", 1234), headers={"Authorization": "Bearer " + token}) as http:
        yield http, path, backend


def write(http, url, body, version=None):
    method = http.put if "/init-profiles/" in url else http.patch
    if version is None:
        version = http.get(SESSION).headers["etag"]
    return method(url, json=body, headers={"If-Match": version})


def test_security_and_lease(site):
    http, path, _ = site
    old = path.read_bytes()
    tag = http.get(SESSION).headers["etag"]
    body = {"logging": False}
    assert http.patch(SESSION, json=body).status_code == 428
    assert http.patch(SESSION, json=body, headers={"Authorization": ""}).status_code == 401
    assert http.patch("http://127.0.0.1:8780" + SESSION, json=body,
                      headers={"If-Match": tag, "X-Forwarded-Proto": "https"}).status_code == 403
    for invalid in ("*", "W/" + tag, tag.strip('"')):
        assert write(http, SESSION, body, invalid).status_code == 412
    assert path.read_bytes() == old
    result = write(http, SESSION, body, tag)
    assert result.status_code == 200 and result.headers["etag"] != tag
    assert write(http, SESSION, {"logging": True}, tag).status_code == 412
    assert http.get("/api/v1/configured-sessions").json()[0]["logging_enabled"] is False


@pytest.mark.parametrize("url,body", [
    (SESSION, {}), (SESSION, {"enabled": "false"}), (SESSION, {"logging": None}),
    (SESSION, {"listen_port": True}), (SESSION, {"listen_port": 80}),
    (SESSION, {"init_profile": "missing"}), (SESSION, {"target": "other"}),
    (TARGET, {"enabled": True, "host": "other"}), (TARGET, {"identity_file": "/bad"}),
    (SESSION, {"copy_profile": dict(FIELDS, name="dev"), "enabled": True}),
    (PROFILE, dict(FIELDS, confirm_users=["other", "test-default"], environment={"A-B": "bad"})),
])
def test_edit_whitelist_and_candidate_validation(site, url, body):
    http, path, _ = site
    old = path.read_bytes()
    assert write(http, url, body).status_code == 422
    assert path.read_bytes() == old


def test_copy_is_atomic_and_retains_other_users(site):
    http, path, _ = site
    old = path.read_bytes()
    edit = {"copy_profile": dict(FIELDS, name="new-work")}
    assert write(http, SESSION, edit).status_code == 200
    assert path.with_name("config.toml.bak").read_bytes() == old
    assert http.get(SESSION).json()["profile"] == dict(FIELDS, name="new-work", used_by=["test-default"])
    assert http.get(PROFILE).json()["used_by"] == ["other"]
    assert http.get(PROFILE).json()["cwd"] == "/old"
    assert write(http, SESSION, edit).status_code == 409
    assert write(http, SESSION, {"init_profile": None}).status_code == 200
    assert http.get(SESSION).json()["profile"] is None
    assert write(http, SESSION, {"init_profile": "work"}).status_code == 200


def test_shared_edit_requires_exact_users_and_can_create_unused_profile(site):
    http, _, _ = site
    assert write(http, PROFILE, dict(FIELDS, confirm_users=["other"])).status_code == 409
    users = ["test-default", "other"]
    assert write(http, PROFILE, dict(FIELDS, confirm_users=users)).status_code == 200
    assert http.get(PROFILE).json() == dict(FIELDS, name="work", used_by=users)
    assert write(http, PROFILE + "2", dict(FIELDS, confirm_users=[])).status_code == 201


def test_disable_does_not_stop_live_or_permit_create(site):
    http, _, backend = site
    backend.list_sessions.return_value = [SessionState("test-default", 0, True)]
    result = write(http, SESSION, {"enabled": False, "logging": False})
    assert result.json() == {"name": "test-default", "actions": []}
    assert http.get(SESSION).json()["unavailable_reason"] == "session_disabled"
    assert http.get("/api/v1/sessions").json()[0]["logging_enabled"] is True
    assert http.post("/api/v1/sessions", json={"configured_session": "test-default"}).status_code == 422
    assert write(http, SESSION, {"listen_port": 3456}).json()["detail"] == "live_runtime"
    assert http.get(ROOT + "/sessions/other").json()["can_create"]
    backend.terminate.assert_not_called()
    backend.coordinator.ensure_session.assert_not_called()


def test_target_preflight_only_connected_and_not_under_lock(site, monkeypatch):
    http, path, backend = site
    assert write(http, TARGET, {"host": "other.example"}).status_code == 409
    assert write(http, TARGET, {"enabled": False}).json()["actions"][0]["action"] == "disable"
    sid = runtime_name_for_session_id("other", "a" * 32)
    backend.list_sessions.return_value = [SessionState(sid, 0)]
    assert write(http, TARGET, {"user": "new"}).json()["detail"] == "live_runtime"
    backend.list_sessions.return_value = []
    monkeypatch.setattr(edits, "_require_stopped", Mock())
    assert write(http, TARGET, {"user": "new", "port": 2022}).status_code == 200
    assert not http.get(TARGET).json()["enabled"]
    def probe(target, config):
        assert target.enabled and target.user == "new" and target.port == 2022
        assert not load_config(path).targets["test"].enabled
        return SimpleNamespace(status=outcome)
    monkeypatch.setattr(edits, "preflight_target", probe)
    for outcome in ("skipped", "failed"):
        assert write(http, TARGET, {"enabled": True}).status_code == 409
    outcome = "connected"
    result = write(http, TARGET, {"enabled": True})
    assert result.status_code == 200
    assert [a["action"] for a in result.json()["actions"]] == ["enable", "verify"]


def test_listener_change_checks_unit_and_ports(site, monkeypatch):
    http, _, _ = site
    change = {"listen_port": 3210}
    assert write(http, SESSION, change).status_code == 409
    assert write(http, SESSION, {"enabled": False}).status_code == 200
    check = Mock(return_value=SimpleNamespace(returncode=0, stdout="active"))
    monkeypatch.setattr(edits.subprocess, "run", check)
    assert write(http, SESSION, change).json()["detail"] == "gateway_running"
    check.return_value = SimpleNamespace(returncode=1, stdout="")
    assert write(http, SESSION, change).status_code == 503
    check.return_value = SimpleNamespace(returncode=0, stdout="inactive")
    free = Mock()
    monkeypatch.setattr(edits, "_port_free", free)
    assert write(http, SESSION, change).status_code == 200
    assert [c.args[1] for c in free.call_args_list] == [2222, 3210]
    assert http.get(SESSION).json()["session"]["listen_port"] == 3210


def test_preflight_cannot_publish_over_a_concurrent_edit(site, monkeypatch):
    http, path, _ = site
    assert write(http, TARGET, {"enabled": False}).status_code == 200

    def probe(target, config):
        import fcntl
        with path.with_name(path.name + ".lock").open() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.write_text(path.read_text() + "\n# interim revision\n")
        return SimpleNamespace(status="connected")

    monkeypatch.setattr(edits, "preflight_target", probe)
    assert write(http, TARGET, {"enabled": True}).status_code == 412
    assert not load_config(path).targets["test"].enabled
    assert "interim revision" in path.read_text()


def remove(http, url, tag=None):
    tag = tag or http.get(ROOT + "/sessions").headers["etag"]
    return http.delete(url, headers={"If-Match": tag})


@pytest.mark.parametrize("dynamic", [False, True])
def test_retirement_blocks_live_and_preserves_archives(site, dynamic):
    from ssh_hub_manager.gateway.session_identity import SessionIdentityError, resolve_session_reference
    from ssh_hub_manager.session_log import LogSpec, new_instance, rotate, write_chunk

    http, path, backend = site
    other = ROOT + "/sessions/other"
    sid = "d" * 32
    runtime = runtime_name_for_session_id("other", sid) if dynamic else "other"
    ref = "other+" + (sid if dynamic else "shared")
    config = load_config(path)
    spec = LogSpec(config.hub.log_dir, config.log_settings)
    directory = new_instance(spec, runtime)
    write_chunk(directory, b"archived output\n", spec.settings)
    rotate(directory)
    logs = "/api/v1/logs"
    entry, = http.get(logs).json()
    assert remove(http, other).json()["detail"] == "disable_first"
    tag = write(http, other, {"enabled": False}).headers["etag"]
    backend.list_sessions.return_value = [SessionState(runtime, 0)]
    old = path.read_bytes()
    assert remove(http, other).json()["detail"] == "live_runtime"
    assert path.read_bytes() == old
    backend.list_sessions.return_value = []
    result = remove(http, other, tag)
    assert result.status_code == 200 and result.headers["etag"] != tag
    assert remove(http, other, tag).status_code == 412
    assert remove(http, other).status_code == http.get(other).status_code == 404
    after = load_config(path)
    assert after.retired_sessions == {"other": "test"}
    assert "other" not in after.sessions
    with pytest.raises(SessionIdentityError):
        resolve_session_reference(after, ref)
    assert http.get(logs, params={"session_id": sid} if dynamic else {}).json() == [entry]
    assert entry["session_ref"] == ref
    assert "archived output" in http.get(logs + "/" + entry["log_id"]).json()["text"]
    backend.list_sessions.return_value = [SessionState(runtime, 0)]
    assert http.get("/api/v1/sessions").json()[0]["mode"] == "unmapped"


def test_delete_guards_and_no_cascade(site, monkeypatch):
    http, path, backend = site
    cfg = load_config(path)
    key = cfg.targets["test"].identity_file
    known = cfg.known_hosts_file
    assert http.request("DELETE", TARGET, json={}).status_code == 422
    assert http.delete("http://127.0.0.1:8780" + TARGET).status_code == 403
    write(http, TARGET, {"enabled": False})
    old = path.read_bytes()
    for url in [TARGET, PROFILE]:
        assert remove(http, url).json()["detail"] == "in_use"
    run = Mock(return_value=SimpleNamespace(stdout="active", returncode=0))
    monkeypatch.setattr(edits.subprocess, "run", run)
    assert remove(http, SESSION).json()["detail"] == "gateway_running"
    run.return_value.returncode = 1
    assert remove(http, SESSION).status_code == 503
    assert old == path.read_bytes()
    run.return_value = SimpleNamespace(stdout="inactive", returncode=0)
    monkeypatch.setattr(edits, "_port_free", Mock(side_effect=edits.Conflict("port_busy")))
    assert remove(http, SESSION).json()["detail"] == "port_busy"
    edits._port_free.side_effect = None
    assert remove(http, SESSION).json()["actions"] == [
        {"session": "test-default", "action": "disable", "listen_port": 2222}]
    assert remove(http, ROOT + "/sessions/other").status_code == 200
    for url in [TARGET, PROFILE]:
        assert http.get(url).json()["used_by"] == []
        assert remove(http, url).status_code == 200
        assert remove(http, url).status_code == 404
    assert key.exists() and known.exists()
    assert load_config(path).retired_sessions == {"other": "test", "test-default": "test"}
    backend.terminate.assert_not_called()


def test_delete_serializes_against_runtime_creation(site):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    http, path, backend = site
    other = ROOT + "/sessions/other"
    service = DashboardService(load_config(path), backend, path=path)
    write(http, other, {"enabled": False})
    checking, release, started = Event(), Event(), Event()

    def check():
        checking.set()
        assert release.wait(5)
        return []

    def create():
        started.set()
        service.create_session("other")

    backend.list_sessions.side_effect = check
    with ThreadPoolExecutor(2) as pool:
        deletion = pool.submit(remove, http, other)
        assert checking.wait(5)
        creation = pool.submit(create)
        try:
            assert started.wait(5)
            assert not creation.done()
        finally:
            release.set()
        assert deletion.result().status_code == 200
        with pytest.raises(ValueError, match="unknown configured session"):
            creation.result()
    backend.coordinator.ensure_session.assert_not_called()
