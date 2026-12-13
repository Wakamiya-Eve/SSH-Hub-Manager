"""Real HTTPS ASGI routes, disposable TOML, no network logins or service changes."""
from dataclasses import replace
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
def site(configured, request):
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
    if getattr(request, "param", None) == "multi":
        path.write_text(path.read_text().replace(
            'listen_host = "127.0.0.1"', 'listen_hosts = ["127.0.0.1", "127.0.0.2"]'
        ))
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


TEMPLATES = ROOT + "/sessions"
NEW = dict(name="fresh", target="test", enabled=True, logging=False, init_profile=None, listen_port=None)


def add(http, tag=None, **fields):
    tag = tag or http.get(TEMPLATES).headers["etag"]
    return http.post(TEMPLATES, json={**NEW, **fields}, headers={"If-Match": tag})


def test_create_requires_complete_whitelisted_body_and_version(site):
    http, path, _ = site
    old = path.read_bytes()
    assert http.post(TEMPLATES, json=NEW).status_code == 428
    assert http.post("http://127.0.0.1:8780" + TEMPLATES, json=NEW).status_code == 403
    tag = http.get(TEMPLATES).headers["etag"]
    for field in NEW:
        body = NEW.copy()
        del body[field]
        assert http.post(TEMPLATES, json=body, headers={"If-Match": tag}).status_code == 422
    for invalid in (dict(target="unknown"), dict(target="test "), dict(init_profile="missing"),
                    dict(init_profile="none"), dict(enabled=1), dict(listen_port="3001"),
                    dict(listen_port=1023), dict(listen_port=65536), dict(name="../bad"),
                    dict(backend="dtach"), dict(identity_file="/private"), dict(password="private")):
        assert add(http, **invalid).status_code == 422
    assert path.read_bytes() == old


def test_create_never_adopts_live_or_retired_identity(site, monkeypatch):
    from ssh_hub_manager.gateway import session_identity

    http, path, backend = site
    write(http, ROOT + "/sessions/other", {"enabled": False})
    assert remove(http, ROOT + "/sessions/other").status_code == 200
    old = path.read_bytes()
    for name in ["test-default", "other", runtime_name_for_session_id("x", "0" * 32)]:
        assert add(http, name=name).json()["detail"] == "name_reserved"
    for name in ["fresh", runtime_name_for_session_id("fresh", "e" * 32)]:
        backend.list_sessions.return_value = [SessionState(name, 0)]
        assert add(http).json()["detail"] == "live_runtime"
    prefix = session_identity._runtime_prefix
    monkeypatch.setattr(session_identity, "_runtime_prefix",
                        lambda name: prefix("other" if name == "fresh" else name))
    assert add(http).json()["detail"] == "name_reserved"
    assert path.read_bytes() == old


def test_create_auto_skips_disabled_and_busy_ports_and_reloads(site, monkeypatch):
    http, path, backend = site
    write(http, SESSION, {"enabled": False})
    path.write_text(path.read_text().replace("listen_port = 2222", "listen_port = 2201"))
    tag = http.get(TEMPLATES).headers["etag"]
    probe = Mock(side_effect=[edits.Conflict("port_busy"), None])
    monkeypatch.setattr(edits, "_port_free", probe)
    assert add(http, listen_port=2201).status_code == 409
    result = add(http, tag, init_profile="work")
    assert [call.args[1] for call in probe.call_args_list] == [2202, 2203]
    assert result.status_code == 201 and result.headers["etag"] != tag
    assert result.json() == {"name": "fresh", "actions": [
        {"session": "fresh", "action": action, "listen_port": 2203} for action in ("enable", "verify")]}
    assert add(http, tag, name="second").status_code == 412
    detail = http.get(TEMPLATES + "/fresh")
    assert detail.headers["etag"] == result.headers["etag"]
    assert detail.json()["session"] == dict(NEW, listen_port=2203, backend="dtach", init_profile="work")
    assert load_config(path).sessions["fresh"].listen_port == 2203
    backend.coordinator.ensure_session.assert_not_called()


@pytest.mark.parametrize("site", ["multi"], indirect=True)
def test_create_inactive_and_check_all_interfaces(site):
    import socket

    http, path, _ = site
    write(http, TARGET, {"enabled": False})
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.2", 0))
        port = reserved.getsockname()[1]
        assert add(http, listen_port=port).json()["detail"] == "port_busy"
    result = add(http, listen_port=port)
    assert result.status_code == 201 and not result.json()["actions"]
    detail = http.get(TEMPLATES + "/fresh").json()
    assert detail["session"] == dict(NEW, listen_port=port, backend="dtach")
    assert detail["unavailable_reason"] == "target_disabled"
    assert detail["listen_hosts"] == ["127.0.0.1", "127.0.0.2"]
    assert remove(http, TEMPLATES + "/absent").status_code == 404


def test_create_with_empty_template_list_and_unavailable_probe(site, monkeypatch):
    http, path, _ = site
    path.write_text(path.read_text().split("[sessions.test-default]")[0])
    assert http.get(TEMPLATES).json() == []
    with monkeypatch.context() as m:
        m.setattr(edits, "_port_free", Mock(side_effect=OSError))
        assert add(http).status_code == 503
        assert http.get(TEMPLATES).json() == []
    assert add(http, enabled=False).json()["actions"] == []
    assert http.get(TEMPLATES + "/fresh").json()["unavailable_reason"] == "session_disabled"


@pytest.mark.parametrize("site", ["multi"], indirect=True)
def test_added_template_serves_both_addresses_exec_sftp_and_stops(site, configured, tmp_path):
    """Exercise a disposable two-hop SSH route without touching systemd or a real target."""
    import asyncio
    import os
    import pwd
    import socket

    import asyncssh
    from ssh_hub_manager.gateway.channel_gateway import serve_gateway

    http, path, _ = site
    _, config, identity, known_hosts = configured
    host, target, client, outbound = [asyncssh.generate_private_key("ssh-ed25519") for _ in range(4)]
    host_file = tmp_path / "hub_host"
    host_file.write_bytes(host.export_private_key())
    host_file.chmod(0o600)
    config.client_auth.authorized_keys_file.write_bytes(client.export_public_key())
    identity.write_bytes(outbound.export_private_key())
    auth = tmp_path / "target_keys"
    auth.write_bytes(outbound.export_public_key())
    root = tmp_path / "files"
    root.mkdir()
    (root / "marker").write_bytes(b"sh17")

    async def respond(process):
        process.stdout.write(process.command.encode())
        process.exit(0)

    async def run():
        async with asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[target], authorized_client_keys=str(auth),
            encoding=None, rdns_lookup=False, process_factory=respond,
            sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(root)),
        ) as server:
            path.write_text(path.read_text().replace("192.0.2.10", "127.0.0.1")
                            .replace("port = 22\n", f"port = {server.get_port()}\n"))
            known_hosts.write_bytes(f"[127.0.0.1]:{server.get_port()} ".encode() + target.export_public_key())
            with socket.socket() as free:
                free.bind(("127.0.0.1", 0))
                port = free.getsockname()[1]
            result = await asyncio.to_thread(add, http, listen_port=port)
            assert result.status_code == 201
            saved = load_config(path)
            gateway = asyncio.create_task(serve_gateway(saved, "fresh", host_file))
            try:
                user = pwd.getpwuid(os.geteuid()).pw_name
                for address in saved.hub.listen_hosts:
                    while True:
                        if gateway.done():
                            await gateway
                            pytest.fail("gateway stopped")
                        try:
                            conn = await asyncssh.connect(
                                address, port=port, username=user, client_keys=[client], agent_path=None,
                                known_hosts=([host.convert_to_public()], [], []), config=None, encoding=None,
                            )
                            break
                        except ConnectionRefusedError:
                            await asyncio.sleep(0.02)
                    async with conn:
                        assert (await conn.run("sh17", check=True)).stdout == b"sh17"
                        async with conn.start_sftp_client() as files:
                            async with files.open("marker", "rb") as marker:
                                assert await marker.read() == b"sh17"
            finally:
                gateway.cancel()
                await asyncio.gather(gateway, return_exceptions=True)
            for address in saved.hub.listen_hosts:
                with pytest.raises(ConnectionRefusedError):
                    await asyncio.open_connection(address, port)

    asyncio.run(asyncio.wait_for(run(), 25))


def test_template_rename_keeps_policy_references_and_history(site, monkeypatch):
    from ssh_hub_manager.session_log import LogSpec, new_instance, rotate, write_chunk

    http, path, backend = site
    change = {"rename_to": "new-name"}
    assert write(http, SESSION, change).json()["detail"] == "disable_first"
    write(http, SESSION, {"enabled": False})
    old = load_config(path)
    spec = LogSpec(old.hub.log_dir, old.log_settings)
    sid = "b" * 32
    runtime = runtime_name_for_session_id("test-default", sid)
    directory = new_instance(spec, runtime)
    write_chunk(directory, b"old content\n", spec.settings)
    rotate(directory)
    log, = http.get("/api/v1/logs").json()
    check = Mock(return_value=SimpleNamespace(stdout="inactive", returncode=0))
    monkeypatch.setattr(edits.subprocess, "run", check)
    monkeypatch.setattr(edits, "_port_free", Mock())
    before = path.read_bytes()
    tag = http.get(SESSION).headers["etag"]
    result = write(http, SESSION, change, tag)
    assert result.status_code == 200 and result.headers["etag"] != tag
    assert result.json() == {"name": "new-name", "actions": [
        {"session": "test-default", "action": "disable", "listen_port": 2222}]}
    assert [c.args[0][-1] for c in check.call_args_list] == [
        f"ssh-hub-channel-gateway-dtach@{name}.service" for name in ("test-default", "new-name")]
    assert write(http, SESSION, change, tag).status_code == 412
    assert path.with_name("config.toml.bak").read_bytes() == before
    assert http.get(SESSION).status_code == 404
    renamed = load_config(path)
    assert renamed.sessions["new-name"] == replace(old.sessions["test-default"], name="new-name")
    assert renamed.retired_sessions == {"test-default": "test"}
    for url in (PROFILE, TARGET):
        assert set(http.get(url).json()["used_by"]) == {"new-name", "other"}
    assert http.get("/api/v1/logs", params={"session_id": sid}).json() == [log]
    assert "old content" in http.get("/api/v1/logs/" + log["log_id"]).json()["text"]
    assert add(http, name="test-default").json()["detail"] == "name_reserved"
    backend.terminate.assert_not_called()


def test_rename_rejects_alias_collisions_active_services_and_mixed_edits(site, monkeypatch):
    http, path, backend = site
    write(http, SESSION, {"enabled": False})
    before = path.read_bytes()
    for body in [{"rename_to": None}, {"rename_to": "a/b"}, {"rename_to": "x", "logging": True}]:
        assert write(http, SESSION, body).status_code == 422
    for name in ("other", "test-default", runtime_name_for_session_id("test", "1" * 32)):
        assert write(http, SESSION, {"rename_to": name}).json()["detail"] == "name_reserved"
    change = {"rename_to": "renamed"}
    for name in ("test-default", "renamed"):
        for runtime in (name, runtime_name_for_session_id(name, "c" * 32)):
            backend.list_sessions.return_value = [SessionState(runtime, 0)]
            assert write(http, SESSION, change).json()["detail"] == "live_runtime"
    backend.list_sessions.return_value = []
    active = SimpleNamespace(stdout="active", returncode=0)
    stopped = SimpleNamespace(stdout="inactive", returncode=0)
    monkeypatch.setattr(edits.subprocess, "run", Mock(side_effect=[active, stopped, active]))
    monkeypatch.setattr(edits, "_port_free", Mock())
    for _ in range(2):
        assert write(http, SESSION, change).json()["detail"] == "gateway_running"
    assert path.read_bytes() == before


def test_rename_without_gateway_and_with_disabled_host(site):
    http, path, _ = site
    write(http, TARGET, {"enabled": False})
    result = write(http, TEMPLATES + "/other", {"rename_to": "renamed"})
    assert result.json() == {"name": "renamed", "actions": []}
    assert load_config(path).sessions["renamed"].enabled
    assert http.get(TEMPLATES + "/renamed").json()["unavailable_reason"] == "target_disabled"
    assert write(http, TEMPLATES + "/renamed", {"rename_to": "other"}).status_code == 409


def test_gateway_requires_https_and_never_guesses_from_configuration(site, monkeypatch):
    http, _, _ = site
    url = ROOT + "/gateway"
    query = Mock(side_effect=OSError("private path"))
    monkeypatch.setattr(app.manager, "query", query)
    assert http.get("http://127.0.0.1:8780" + url).status_code == 403
    assert http.get(url, headers={"Authorization": "bad"}).status_code == 401
    query.assert_not_called()
    assert http.get(url).json() == {"detail": "gateway_unavailable"}
    query.side_effect = None
    query.return_value = dict(pid=123, revision="a"*64, private="secret", listeners=[
        dict(name="test-default", port=2222, addresses=[], state="stopped")])
    result = http.get(url)
    assert result.status_code == 200 and "secret" not in result.text
    assert result.json()["listeners"][0]["state"] == "stopped"
    assert http.get(ROOT + "/sessions").json()[0]["can_create"]


def test_gateway_apply_separate_from_persistence(site, monkeypatch):
    http, path, _ = site
    url = ROOT + "/gateway/apply"
    query = Mock(side_effect=OSError("unreachable"))
    monkeypatch.setattr(app.manager, "query", query)
    result = write(http, SESSION, {"logging": False})
    assert result.status_code == 200 and result.headers["x-gateway-apply"] == "unconfirmed"
    assert not load_config(path).sessions["test-default"].logging
    tag = result.headers["etag"]
    assert query.call_args.kwargs["apply"] == tag.strip('"')
    headers = {"If-Match": tag}
    assert http.post(url).status_code == 428
    assert http.post(url, headers={"If-Match": '"'+ '0'*64 + '"'}).status_code == 412
    assert http.post(url, headers=headers, json={"command": "restart"}).status_code == 422
    assert http.post("http://127.0.0.1:8780" + url, headers=headers).status_code == 403
    query.assert_called_once()
    assert http.post(url, headers=headers).status_code == 503
    query.side_effect = app.StaleRevision
    assert http.post(url, headers=headers).status_code == 412
    query.side_effect = None
    query.return_value = dict(pid=123, revision=tag.strip('"'), listeners=[
        dict(name="test-default", port=2222, addresses=[], state="failed", error="bind_failed")])
    assert http.post(url, headers=headers).json()["listeners"][0]["state"] == "failed"
    assert write(http, SESSION, {"logging": False}).headers["x-gateway-apply"] == "partial"
    query.return_value["listeners"][0].update(state="listening", error=None, addresses=["127.0.0.1"])
    assert write(http, SESSION, {"logging": False}).headers["x-gateway-apply"] == "applied"


def test_unified_rename_checks_actual_port_without_stopping_global_service(site, monkeypatch):
    http, _, _ = site
    monkeypatch.setattr(edits, "unified_running", lambda config: True)
    legacy = Mock(side_effect=AssertionError("unexpected systemctl"))
    monkeypatch.setattr(edits, "_require_inactive_unit", legacy)
    assert write(http, SESSION, {"enabled": False}).status_code == 200
    port = Mock(side_effect=edits.Conflict("port_busy"))
    monkeypatch.setattr(edits, "_port_free", port)
    assert write(http, SESSION, {"rename_to": "new-name"}).status_code == 409
    port.side_effect = None
    assert write(http, SESSION, {"rename_to": "new-name"}).status_code == 200
    legacy.assert_not_called()


def test_rename_enabled_host_updates_all_template_references_only(site, monkeypatch):
    http, path, backend = site
    backend.list_sessions.return_value = [SessionState("test-default", 1)]
    monkeypatch.setattr(edits, "preflight_target", Mock(side_effect=AssertionError))
    path.write_text(path.read_text() + '''
[targets.spare]
enabled = false
[sessions.spare]
target = "spare"
[retired_sessions]
past = "test"
''')
    before = load_config(path)
    old_bytes = path.read_bytes()
    tag = http.get(TARGET).headers["etag"]
    response = write(http, TARGET, {"rename_to": "lab-01"}, tag)
    assert response.status_code == 200 and response.json()["name"] == "lab-01"
    assert path.with_suffix(".toml.bak").read_bytes() == old_bytes
    assert http.get(TARGET).status_code == 404
    assert http.get(ROOT + "/targets/lab-01").json()["used_by"] == ["test-default", "other"]
    assert http.get(SESSION).json()["target"]["name"] == "lab-01"
    after = load_config(path)
    assert after.targets["lab-01"] == replace(before.targets["test"], name="lab-01")
    for name in ("other", "test-default"):
        assert after.sessions[name] == replace(before.sessions[name], target="lab-01")
    assert after.sessions["spare"] == before.sessions["spare"]
    assert after.retired_sessions == before.retired_sessions
    assert write(http, TARGET, {"rename_to": "unexpected"}, tag).status_code == 412
    assert load_config(path) == after


def test_rename_host_rejects_duplicate_invalid_and_mixed_changes(site):
    http, path, _ = site
    path.write_text(path.read_text() + '\n[targets.used]\nenabled = false\n')
    before = path.read_bytes()
    for name in ("test", "used"):
        result = write(http, TARGET, {"rename_to": name})
        assert result.status_code == 409 and result.json()["detail"] == "target_name_taken"
    for name in ("", " bad", "../collision", "-bad", "x" * 65, None):
        assert write(http, TARGET, {"rename_to": name}).status_code == 422
    for extra in ({"enabled": False}, {"port": 2022}, {"identity_name": "stolen"}):
        assert write(http, TARGET, {"rename_to": "fresh", **extra}).status_code == 422
    assert path.read_bytes() == before


def test_rename_unused_placeholder_and_agent(site):
    http, path, _ = site
    path.write_text(path.read_text() + '''
[credentials.providers.client]
type = "forwarded_agent"
[targets.unused]
enabled = false
[targets.agent]
enabled = false
credential_provider = "client"
''')
    for name in ("unused", "agent"):
        before = load_config(path).targets[name]
        assert write(http, ROOT + "/targets/" + name, {"rename_to": name + "-new"}).status_code == 200
        assert load_config(path).targets[name + "-new"] == replace(before, name=name + "-new")
