"""SH-08 agent socket validation, refresh and parallel credential modes."""

from dataclasses import replace
import os
from pathlib import Path
import socket
import subprocess

import pytest

from ssh_hub_manager.agent import (
    AGENT_REFRESH_COMMAND, agent_status, refresh_agent, select_agent,
)
from ssh_hub_manager.config import load_config
from ssh_hub_manager.credentials import CredentialProviderError, validate_agent_socket
from ssh_hub_manager.gateway.dispatch import dispatch_request
from ssh_hub_manager.gateway.listener import render_listener_config
from ssh_hub_manager.gateway.shell import GatewayError, open_session
from ssh_hub_manager.transport import SSHTransportError, build_target_command


@pytest.fixture
def agent_config(configured):
    path, _, _, _ = configured
    raw = path.read_text().replace('credential_provider = "hub_local"',
                                   'credential_provider = "windows_agent"')
    raw = "\n".join(line for line in raw.splitlines() if not line.startswith("identity_file"))
    path.write_text(raw + '\n[credentials.providers.windows_agent]\ntype = "forwarded_agent"\n')
    return load_config(path)


@pytest.fixture
def sockets(tmp_path, monkeypatch):
    # Keep Unix socket path short independently of the pytest temp directory.
    import tempfile
    directory = tempfile.TemporaryDirectory(prefix="sh-agent-")
    live = []
    for name in ("a", "b"):
        path = str(Path(directory.name) / name)
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(path)
        listener.listen()
        live.append((path, listener))
    # Probe is mocked; socket type/owner checks remain real.
    def probe(value):
        return validate_agent_socket(value, run=lambda argv, **kw:
                                     subprocess.CompletedProcess(argv, 0))
    monkeypatch.setattr("ssh_hub_manager.agent.validate_agent_socket", probe)
    monkeypatch.setattr("ssh_hub_manager.credentials.validate_agent_socket", probe)
    try:
        yield live
    finally:
        for _, sock in live:
            sock.close()
        directory.cleanup()


def test_refresh_replaces_reference_and_expired_fails(agent_config, sockets):
    a, b = (item[0] for item in sockets)
    assert refresh_agent(agent_config, "test-default", a) == a
    assert select_agent(agent_config, "test-default", None) == a
    assert refresh_agent(agent_config, "test-default", b) == b
    assert select_agent(agent_config, "test-default", None) == b
    ref = agent_config.hub.state_dir / "agents/test-default.socket"
    assert ref.stat().st_mode & 0o777 == 0o600
    os.unlink(b)
    assert not agent_status(agent_config, "test-default")[0]
    with pytest.raises(CredentialProviderError, match="expired"):
        select_agent(agent_config, "test-default", None)
    # Broken current socket cannot fall back to an unrelated reference.
    with pytest.raises(CredentialProviderError, match="expired"):
        select_agent(agent_config, "test-default", b)


@pytest.mark.parametrize("mode", ["preflight", "shell", "sftp", "exec"])
def test_agent_transport_no_private_key_fallback(agent_config, sockets, mode):
    path = sockets[0][0]
    kwargs = {"exec_command": "true"} if mode == "exec" else {}
    argv = build_target_command(agent_config, "test", mode=mode, agent_socket=path, **kwargs)
    assert f'IdentityAgent="{path}"' in argv
    assert "IdentityFile=none" in argv
    assert "ForwardAgent=no" in argv and "StrictHostKeyChecking=yes" in argv
    assert "-i" not in argv
    with pytest.raises(SSHTransportError, match="no SSH_AUTH_SOCK"):
        build_target_command(agent_config, "test", mode=mode, **kwargs)


def test_local_provider_ignores_agent(configured):
    _, config, key, _ = configured
    argv = build_target_command(config, "test", mode="shell", agent_socket="/does/not/exist")
    assert "IdentityAgent=none" in argv and str(key) in argv
    assert select_agent(config, "test-default", "/does/not/exist") is None


def test_agent_public_selector_only(agent_config, sockets, tmp_path):
    key = tmp_path / "selection.pub"
    key.write_text("ssh-ed25519 AAAATEST comment\n")
    config = replace(agent_config, targets={"test": replace(agent_config.targets["test"], identity_file=key)})
    argv = build_target_command(config, "test", mode="sftp", agent_socket=sockets[0][0])
    assert "IdentitiesOnly=yes" in argv and str(key) in argv
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n")
    with pytest.raises(SSHTransportError, match="public key"):
        build_target_command(config, "test", mode="shell", agent_socket=sockets[0][0])


def test_probe_rejects_non_socket_and_empty_agent(tmp_path, sockets):
    file = tmp_path / "not-socket"
    file.touch()
    with pytest.raises(CredentialProviderError, match="Unix socket"):
        validate_agent_socket(str(file))
    with pytest.raises(CredentialProviderError, match="no identities"):
        validate_agent_socket(sockets[0][0], run=lambda argv, **kw: subprocess.CompletedProcess(argv, 1))


def test_existing_shell_reattaches_after_agent_expires(agent_config, sockets):
    class Coordinator:
        def __init__(self, backend):
            self.backend = backend

        def open_session(self, name, launch, *, log_spec=None, on_ready=None):
            # Mirror SessionCoordinator.open_session while keeping this test
            # focused on agent refresh/expiry rather than runtime implementation.
            self.backend.ensure_session(name, launch, log=log_spec)
            if on_ready is not None:
                on_ready()
            return self.backend.attach(name)

    class Backend:
        def __init__(self):
            self.argv = None
            self.coordinator = Coordinator(self)

        def ensure_session(self, name, launch, *, log=None):
            if self.argv is None:
                self.argv = launch()

        def attach(self, name):
            return 0

    backend = Backend()
    a = sockets[0][0]
    assert open_session(agent_config, "test-default", backend_factory=lambda *_: backend,
                        environ={"SSH_AUTH_SOCK": a}) == 0
    argv = backend.argv
    os.unlink(a)
    assert open_session(agent_config, "test-default", backend_factory=lambda *_: backend,
                        environ={}) == 0
    assert backend.argv is argv
    with pytest.raises(CredentialProviderError, match="expired"):
        open_session(agent_config, "test-default", backend_factory=lambda *_: Backend(), environ={})


def test_listener_allows_only_agent_forwarding(agent_config):
    session = replace(agent_config.sessions["test-default"], listen_port=2201)
    config = replace(agent_config, sessions={session.name: session})
    lines = render_listener_config(config, session.name, user="hubuser",
                                   host_key=Path("/etc/ssh/key"), python_executable="/opt/hub/bin/python").splitlines()
    assert "DisableForwarding no" in lines and "AllowAgentForwarding yes" in lines
    assert "AllowTcpForwarding no" in lines and "AllowStreamLocalForwarding no" in lines
    assert "X11Forwarding no" in lines and "PermitTunnel no" in lines


def test_explicit_refresh_channel(agent_config, sockets, capsys):
    held = []
    a = sockets[0][0]
    env = {"SSH_ORIGINAL_COMMAND": AGENT_REFRESH_COMMAND, "SSH_AUTH_SOCK": a}
    assert dispatch_request(agent_config, "test-default", environ=env, is_terminal=False,
                            hold=lambda: held.append(True)) == 0
    assert held == [True] and "keep this connection open" in capsys.readouterr().out
    assert select_agent(agent_config, "test-default", None) == a
    with pytest.raises(GatewayError, match="non-PTY"):
        dispatch_request(agent_config, "test-default", environ=env, is_terminal=True)
