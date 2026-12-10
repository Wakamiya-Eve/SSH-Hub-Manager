"""SH-04 routing, listener and profile regression tests."""

from dataclasses import replace
import os
from pathlib import Path
import shlex
import subprocess

import pytest

from ssh_hub_manager.cli import main
from ssh_hub_manager.config import ConfigError, load_config
from ssh_hub_manager.gateway.listener import render_listener_config
from ssh_hub_manager.gateway.shell import GatewayError, dispatch_shell, open_session
from ssh_hub_manager.models import InitProfile
from ssh_hub_manager.profiles import ProfileError, build_profile_command


class FakeCoordinator:
    def __init__(self, backend):
        self.backend = backend

    def open_session(self, name, launch, *, log_spec=None, on_ready=None):
        self.backend.ensure_session(name, launch, log=log_spec)
        if on_ready is not None:
            on_ready()
        return self.backend.attach(name)

    def attach_existing_session(self, name):
        from ssh_hub_manager.backends.base import BackendError
        if name not in self.backend.sessions:
            raise BackendError(
                f"persistent session does not exist; refusing to create a replacement: {name}"
            )
        return self.backend.attach(name)


class FakeBackend:
    def __init__(self):
        self.sessions = {}
        self.attachments = []
        self.coordinator = FakeCoordinator(self)

    def ensure_session(self, name, launch, *, log=None):
        if name in self.sessions:
            return False
        self.sessions[name] = launch()
        return True

    def attach(self, name):
        self.attachments.append(name)
        return 0


def _listener_config(configured):
    path, _, _, _ = configured
    raw = path.read_text().replace("logging = true", "logging = true\nlisten_port = 2201")
    path.write_text(raw)
    return load_config(path)


def test_default_session_reuses_existing_process_without_key(configured):
    _, config, key, _ = configured
    backend = FakeBackend()
    factory = lambda *_: backend
    assert open_session(config, "test-default", backend_factory=factory) == 0
    argv = backend.sessions["test-default"]
    assert "-tt" in argv
    assert argv[-1] == "tester@192.0.2.10"
    key.unlink()
    assert open_session(config, "test-default", backend_factory=factory) == 0
    assert backend.sessions["test-default"] is argv
    assert backend.attachments == ["test-default", "test-default"]


def test_distinct_profiles_are_independent(configured):
    _, config, _, _ = configured
    base = config.sessions["test-default"]
    profile = InitProfile("work", cwd="~/work", commands=("source .venv/bin/activate",),
                          environment={"MODE": "dev"})
    config = replace(config, sessions={base.name: base, "work": replace(base, name="work", init_profile="work")},
                     init_profiles={"work": profile})
    backend = FakeBackend()
    for name in ("test-default", "work"):
        assert open_session(config, name, backend_factory=lambda *_: backend) == 0
    assert backend.sessions["test-default"][-1] == "tester@192.0.2.10"
    assert backend.sessions["work"][-1] == build_profile_command(profile)


def _session_env(configured_name, session_id, mode):
    from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
    return {
        "SSH_TTY": "/dev/pts/1",
        "SSH_HUB_ALLOWED_USER": "ssh-hub",
        "SSH_HUB_SESSION_MODE": mode,
        "SSH_HUB_SESSION_ID": session_id,
        "SSH_HUB_RUNTIME_SESSION": runtime_name_for_session_id(
            configured_name, session_id
        ),
    }


def test_create_uses_dynamic_runtime_and_reuses_same_transport_identity(configured):
    _, config, _, _ = configured
    backend = FakeBackend()
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    env = _session_env("test-default", session_id, "create")

    # Multiple Shell channels on one SSH transport carry the same identity.
    assert dispatch_shell(
        config, "test-default", environ=env, is_terminal=True,
        backend_factory=lambda *_: backend,
    ) == 0
    assert dispatch_shell(
        config, "test-default", environ=env, is_terminal=True,
        backend_factory=lambda *_: backend,
    ) == 0

    runtime_name = env["SSH_HUB_RUNTIME_SESSION"]
    assert list(backend.sessions) == [runtime_name]
    assert backend.attachments == [runtime_name, runtime_name]
    assert backend.sessions[runtime_name][-1] == "tester@192.0.2.10"


def test_create_announces_id_only_after_runtime_is_ready(configured, capsys):
    _, config, _, _ = configured
    backend = FakeBackend()
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    env = _session_env("test-default", session_id, "create")

    assert dispatch_shell(
        config, "test-default", environ=env, is_terminal=True,
        backend_factory=lambda *_: backend,
    ) == 0

    _, stderr = capsys.readouterr()
    assert session_id in stderr
    assert f"ssh-hub+{session_id}" in stderr
    assert env["SSH_HUB_RUNTIME_SESSION"] in backend.sessions


def test_distinct_create_identities_create_independent_runtimes(configured):
    _, config, _, _ = configured
    backend = FakeBackend()
    ids = [
        "a83f29d17c4e6b908a2d51f3e7c60942",
        "c194e72b63a18f0d9e572ac4016b8357",
    ]
    for session_id in ids:
        assert dispatch_shell(
            config, "test-default",
            environ=_session_env("test-default", session_id, "create"),
            is_terminal=True,
            backend_factory=lambda *_: backend,
        ) == 0

    assert len(backend.sessions) == 2
    assert len(set(backend.sessions)) == 2
    assert backend.attachments == list(backend.sessions)


def test_resume_existing_runtime_attaches_without_relaunch(configured):
    _, config, _, _ = configured
    backend = FakeBackend()
    env = _session_env(
        "test-default", "a83f29d17c4e6b908a2d51f3e7c60942", "resume"
    )
    runtime_name = env["SSH_HUB_RUNTIME_SESSION"]
    backend.sessions[runtime_name] = ["already-running-shell"]

    assert dispatch_shell(
        config, "test-default", environ=env, is_terminal=True,
        backend_factory=lambda *_: backend,
    ) == 0
    assert backend.sessions[runtime_name] == ["already-running-shell"]
    assert backend.attachments == [runtime_name]


def test_resume_requires_existing_runtime_and_does_not_create(configured):
    _, config, _, _ = configured
    backend = FakeBackend()
    env = _session_env(
        "test-default", "a83f29d17c4e6b908a2d51f3e7c60942", "resume"
    )
    from ssh_hub_manager.backends.base import BackendError
    with pytest.raises(BackendError, match="does not exist"):
        dispatch_shell(
            config, "test-default", environ=env, is_terminal=True,
            backend_factory=lambda *_: backend,
        )
    assert backend.sessions == {}
    assert backend.attachments == []


def test_dispatch_keeps_shared_default_compatibility(configured):
    _, config, _, _ = configured
    backend = FakeBackend()
    assert dispatch_shell(
        config, "test-default",
        environ={"SSH_TTY": "/dev/pts/1"},
        is_terminal=True,
        backend_factory=lambda *_: backend,
    ) == 0
    assert list(backend.sessions) == ["test-default"]


def test_dispatch_requires_pty_and_rejects_exec(configured):
    _, config, _, _ = configured
    def forbidden(*_):
        pytest.fail("must not reach backend")
    for env, terminal in [
        ({}, True), ({"SSH_TTY": "/dev/pts/1"}, False),
        ({"SSH_TTY": "/dev/pts/1", "SSH_ORIGINAL_COMMAND": "id"}, True),
        ({"SSH_TTY": "/dev/pts/1", "SSH_ORIGINAL_COMMAND": ""}, True),
    ]:
        with pytest.raises(GatewayError):
            dispatch_shell(config, "test-default", environ=env, is_terminal=terminal,
                           backend_factory=forbidden)
    backend = FakeBackend()
    assert dispatch_shell(config, "test-default", environ={"SSH_TTY": "/dev/pts/1"},
                          is_terminal=True, backend_factory=lambda *_: backend) == 0


def test_disabled_and_unknown_session_fail(configured):
    _, config, _, _ = configured
    with pytest.raises(GatewayError, match="unknown session"):
        open_session(config, "missing")
    disabled = replace(config, targets={"test": replace(config.targets["test"], enabled=False)})
    with pytest.raises(GatewayError, match="disabled"):
        open_session(disabled, "test-default")


def test_listener_is_fixed_key_only_and_has_sftp_marker(configured):
    config = _listener_config(configured)
    output = render_listener_config(config, "test-default", user="hubuser",
                                    host_key=Path("/etc/ssh/ssh_host_ed25519_key"),
                                    python_executable="/opt/hub/.venv/bin/python")
    for line in (
        "Port 2201", "ListenAddress 127.0.0.1", "AllowUsers hubuser",
        "PermitRootLogin no", "AuthenticationMethods publickey",
        "PasswordAuthentication no", "DisableForwarding yes",
        "PermitUserRC no", "PermitTTY yes",
        f"ForceCommand /opt/hub/.venv/bin/python -m ssh_hub_manager --config {config.source_path} gateway-dispatch test-default",
    ):
        assert line in output.splitlines()
    assert "Subsystem sftp /bin/false ssh-hub-sftp-v1" in output.splitlines()


def test_legacy_listener_renders_all_configured_addresses(configured):
    config = _listener_config(configured)
    path = config.source_path
    raw = path.read_text(encoding="utf-8").replace(
        'listen_host = "127.0.0.1"',
        'listen_hosts = ["192.168.7.21", "10.144.144.4"]',
    )
    path.write_text(raw, encoding="utf-8")
    config = load_config(path)
    output = render_listener_config(
        config, "test-default", user="hubuser", host_key=Path("/etc/ssh/host_key")
    )
    assert "ListenAddress 192.168.7.21" in output.splitlines()
    assert "ListenAddress 10.144.144.4" in output.splitlines()


def test_listener_rejects_root_wildcard_and_unsafe_paths(configured):
    config = _listener_config(configured)
    kwargs = {"user": "hubuser", "host_key": Path("/etc/ssh/host_key"),
              "python_executable": "/usr/bin/python3"}
    with pytest.raises(GatewayError, match="non-root"):
        render_listener_config(config, "test-default", **{**kwargs, "user": "root"})
    for host in ("0.0.0.0", "::", "fe80::1%bad\nPort 1234"):
        modified = replace(config, hub=replace(config.hub, listen_host=host))
        with pytest.raises(GatewayError):
            render_listener_config(modified, "test-default", **kwargs)
    with pytest.raises(GatewayError, match="safe ASCII"):
        render_listener_config(config, "test-default", **{**kwargs, "host_key": Path("/tmp/key bad")})


def test_duplicate_listener_ports_and_backend_mismatch_rejected(configured):
    path, _, _, _ = configured
    raw = path.read_text().replace("logging = true", "logging = true\nlisten_port = 2201")
    path.write_text(raw + '\n[sessions.other]\ntarget = "test"\nlisten_port = 2201\n')
    with pytest.raises(ConfigError, match="duplicates"):
        load_config(path)
    path.write_text(raw.replace('backend = "tmux"', 'backend = "other"'))
    with pytest.raises(ConfigError, match="must match"):
        load_config(path)


def test_cli_gateway_config(configured, capsys):
    config = _listener_config(configured)
    assert main(["--config", str(config.source_path), "gateway-config", "test-default",
                 "--user", "hubuser", "--host-key", "/etc/ssh/host_key"]) == 0
    assert "Port 2201" in capsys.readouterr().out


def test_profile_literals_and_validation():
    assert build_profile_command(None) is None
    profile = InitProfile("test", cwd="~/space path",
                          environment={"VALUE": "$(touch /tmp/never-run); literal"})
    command = build_profile_command(profile)
    assert command.startswith("exec bash -c ")
    wrapper = shlex.split(command)[3]
    assert "ssh-hub-rc." in wrapper
    assert "bash --rcfile" in wrapper
    with pytest.raises(ProfileError, match="environment"):
        build_profile_command(InitProfile("invalid", environment={"BAD-NAME": "x"}))


def test_profile_initializes_actual_interactive_bash(tmp_path):
    """Local Bash subprocess; no real target or tmux needed."""
    home = tmp_path / "home"
    home.mkdir()
    work = home / "space path"
    work.mkdir()
    (home / ".bashrc").write_text(":\n")
    (work / "activate").write_text("export VIRTUAL_ENV=local-test\n")
    profile = InitProfile("work", cwd="~/space path",
                          environment={"VALUE": "$(echo not-evaluated); literal"},
                          commands=("source ./activate", "local_value=kept", "my_func() { printf function-ok; }"))
    result = subprocess.run(build_profile_command(profile), shell=True, executable="/bin/sh",
                            input='printf "CHECK:%s|%s|%s|%s|" "$PWD" "$VALUE" "$VIRTUAL_ENV" "$local_value"\nmy_func\nexit\n',
                            env={**os.environ, "HOME": str(home), "TMPDIR": str(tmp_path),
                                 "TERM": "dumb"}, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert f"CHECK:{work}|$(echo not-evaluated); literal|local-test|kept|function-ok" in result.stdout
    assert not list(tmp_path.glob("ssh-hub-rc.*"))


def test_failed_profile_does_not_leave_partial_shell(tmp_path):
    profile = InitProfile("bad", cwd=str(tmp_path / "missing"))
    result = subprocess.run(build_profile_command(profile), shell=True, executable="/bin/sh",
                            input="echo MUST_NOT_RUN\nexit\n", text=True,
                            capture_output=True, timeout=10,
                            env={**os.environ, "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "TERM": "dumb"})
    assert result.returncode != 0
    assert "initialization cd failed" in result.stderr
    assert "MUST_NOT_RUN" not in result.stdout


def test_dtach_transport_can_reattach_but_never_recreate_closed_id(configured, tmp_path):
    from ssh_hub_manager.backends import BackendError
    from ssh_hub_manager.gateway.channel_gateway import GatewaySSHServer

    config = configured[1]
    session = replace(config.sessions["test-default"], backend="dtach")
    config = replace(config, sessions={session.name: session},
                     session_backend=replace(config.session_backend, kind="dtach"))
    backend = FakeBackend()
    server = GatewaySSHServer(config, session.name, "ssh-hub", tmp_path / "xauth")
    server.begin_auth("ssh-hub")
    identity = server.session_identity

    def dispatch(mode):
        env = _session_env(session.name, identity.session_id, mode)
        fds = server.shell_create_fds(env)
        assert bool(fds) == (mode == "create")
        return dispatch_shell(config, session.name, environ=env, is_terminal=True,
                              backend_factory=lambda *_: backend)

    try:
        assert dispatch("create") == dispatch("create") == 0
        assert dispatch("resume") == 0
        del backend.sessions[identity.runtime_name]
        with pytest.raises(GatewayError, match="ended"):
            dispatch("create")
        with pytest.raises(BackendError, match="refusing"):
            dispatch("resume")
        assert not backend.sessions
        assert server.shell_create_fds({"SSH_HUB_SESSION_MODE": "shared"}) == ()
        assert server.shell_create_fds({}) == ()
    finally:
        server.connection_lost(None)
