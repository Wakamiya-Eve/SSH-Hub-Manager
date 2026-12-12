"""Policy changes on established transports and persistent shell identities."""

import asyncio
import fcntl
from unittest.mock import Mock

import asyncssh
import pytest

from ssh_hub_manager.backends import BackendError, SessionState
from ssh_hub_manager.config import load_config
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.channel_gateway import GatewaySSHServer
from ssh_hub_manager.gateway.exec import relay_exec
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
from ssh_hub_manager.gateway.sftp import relay_sftp
from ssh_hub_manager.gateway.shell import GatewayError, dispatch_shell
from ssh_hub_manager.transport import SSHTransportError


@pytest.fixture
def hub(configured):
    path = configured[0]
    path.write_text(path.read_text().replace('"tmux"', '"dtach"') + "listen_port = 2201\n")
    path.chmod(0o600)
    return path, load_config(path)


@pytest.mark.parametrize("level", ["template", "target"])
def test_disable_blocks_new_channels_but_keeps_existing_shells(hub, level):
    path, original = hub
    name = "test-default"
    sid = "a" * 32
    runtime = runtime_name_for_session_id(name, sid)
    server = GatewaySSHServer(original, name, "hub", path.parent / "xauth")
    server.connection = Mock()
    server._target_connection = Mock()
    server._target_connection.is_closed.return_value = False
    if level == "target":
        path.write_text(path.read_text().replace("enabled = true", "enabled = false"))
    else:
        path.write_text(path.read_text() + "enabled = false\n")
    config = load_config(path)
    backend = Mock()
    existing = {runtime: object(), name: object()}

    def attach(key):
        if key not in existing:
            raise BackendError("missing")
        return existing[key]

    backend.coordinator.attach_existing_session.side_effect = attach

    def shell(mode):
        env = {"SSH_TTY": "pty", "SSH_HUB_SESSION_MODE": mode}
        if mode != "shared":
            env.update(SSH_HUB_SESSION_ID=sid, SSH_HUB_RUNTIME_SESSION=runtime)
        return dispatch_shell(original, name, environ=env, is_terminal=True, backend_factory=lambda *_: backend)

    assert shell("resume") is existing[runtime]
    assert shell("shared") is existing[name]
    with pytest.raises(GatewayError, match="disabled"):
        shell("create")
    existing.clear()
    for mode in ("resume", "shared"):
        with pytest.raises(BackendError):
            shell(mode)
    backend.coordinator.open_session.assert_not_called()
    with pytest.raises(SSHTransportError):
        relay_exec(config, name, command="true", exec_process=Mock())
    with pytest.raises(GatewayError):
        relay_sftp(config, name, exec_process=Mock())
    with pytest.raises(GatewayError):
        asyncio.run(server.channel_policy())
    with pytest.raises(asyncssh.ChannelOpenError):
        asyncio.run(server._get_target_connection())
    server._target_connection.close.assert_not_called()
    assert asyncio.run(server.channel_policy(recover=True)) == config


def test_changed_port_rejects_old_gateway_even_for_recovery(hub):
    path, original = hub
    server = GatewaySSHServer(original, "test-default", "hub", path.parent / "xauth")
    path.write_text(path.read_text().replace("2201", "2202"))
    with pytest.raises(GatewayError):
        asyncio.run(server.channel_policy(recover=True))


def test_guard_covers_creation_only(hub):
    path, config = hub
    backend = Mock()
    def open_session(name, launch, *, on_ready, **kwargs):
        with path.with_name(path.name + ".lock").open() as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            on_ready()
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return 0
    backend.coordinator.open_session.side_effect = open_session
    assert dispatch_shell(config, "test-default", environ={"SSH_TTY": "pty"}, is_terminal=True,
                          backend_factory=lambda *_: backend) == 0


def test_old_logging_policy_survives_template_edit(hub):
    _, config = hub
    backend = Mock()
    state = SessionState("test-default", 0, logging_enabled=False)
    backend.list_sessions.return_value = [state]
    backend.health.return_value = state
    backend.output_tap.active_id.return_value = None
    def stop(name, *, before_stop):
        before_stop()
        backend.health.return_value = None
    backend.terminate.side_effect = stop
    service = DashboardService(config, backend)
    assert config.sessions[state.name].logging
    assert not service.list_sessions()[0]["logging_enabled"]
    assert service.close_and_archive("test-default+shared")["archive_status"] == "disabled"


def test_dtach_policy_round_trip_without_a_real_terminal(tmp_path, monkeypatch):
    from ssh_hub_manager.backends.dtach_runtime import DtachSessionRuntime, _read_json, _write_json
    runtime = object.__new__(DtachSessionRuntime)
    runtime.sessions_dir = tmp_path
    path = runtime.metadata_path("lab")
    _write_json(path, {"mode": "process", "pid": 123, "start_time": 456})
    monkeypatch.setattr(runtime, "_socket_exists", lambda name: True)
    monkeypatch.setattr(runtime, "_metadata_alive", lambda metadata: True)
    monkeypatch.setattr(runtime, "_attached_count", lambda name: 0)
    assert runtime.health("lab").logging_enabled is None
    runtime.record_policy("lab", False, "replay-a")
    assert runtime.health("lab").logging_enabled is False
    assert _read_json(path) == {"mode": "process", "pid": 123, "start_time": 456,
                               "logging": False, "initial_tap_id": "replay-a"}
