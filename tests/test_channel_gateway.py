from __future__ import annotations

import asyncio
import os
import sys
import termios
import time
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager
from dataclasses import replace
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

from ssh_hub_manager.config import load_config
from ssh_hub_manager.gateway import channel_gateway as gateway


class FakeWriter:
    def __init__(self):
        self.data = bytearray()
        self.eof = False
        self.closed = False

    def write(self, data):
        self.data.extend(data)

    async def drain(self):
        return None

    def write_eof(self):
        self.eof = True

    def close(self):
        self.closed = True

    async def wait_closed(self):
        return None


class FakeListener:
    def __init__(self, port=4555):
        self.port = port
        self.closed = False

    def get_port(self):
        return self.port

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, *, allowed=True, options=None):
        self.allowed = allowed
        self.options = options or {}
        self.opened = []
        self.closed = False

    def check_key_permission(self, permission):
        return self.allowed

    def get_key_option(self, name):
        return self.options.get(name)

    def get_certificate_option(self, name):
        return None

    def close(self):
        self.closed = True

    def get_agent_path(self):
        return None

    async def open_connection(self, *args, **kwargs):
        self.opened.append((args, kwargs))
        reader = asyncio.StreamReader()
        reader.feed_eof()
        return reader, FakeWriter()

    async def open_unix_connection(self, *args, **kwargs):
        self.opened.append((args, kwargs))
        reader = asyncio.StreamReader()
        reader.feed_eof()
        return reader, FakeWriter()


def test_hub_local_target_connection_options_are_explicit(configured):
    _, config, key, known_hosts = configured
    options = gateway.build_target_connection_options(config, "test-default")
    assert options["host"] == "192.0.2.10"
    assert options["port"] == 22
    assert options["username"] == "tester"
    assert options["client_keys"] == [str(key)]
    assert options["agent_path"] is None
    assert options["known_hosts"] == str(known_hosts)
    assert options["config"] is None
    assert options["preferred_auth"] == ["publickey"]
    assert options["password_auth"] is False
    assert options["kbdint_auth"] is False
    assert options["gss_auth"] is False
    assert options["gss_kex"] is False
    assert options["host_based_auth"] is False
    assert options["agent_forwarding"] is False


def test_forwarded_agent_options_use_only_the_registered_socket(
    configured, monkeypatch, tmp_path
):
    path, config, key, known_hosts = configured
    raw = path.read_text(encoding="utf-8")
    raw = raw.replace(
        '[credentials.providers.hub_local]\ntype = "hub_local"',
        '[credentials.providers.forwarded]\ntype = "forwarded_agent"',
    )
    raw = raw.replace(
        'credential_provider = "hub_local"',
        'credential_provider = "forwarded"',
    )
    public_key = path.parent / "id_ed25519.pub"
    public_key.write_text("ssh-ed25519 AAAATEST hub-agent\n", encoding="utf-8")
    public_key.chmod(0o644)
    raw = raw.replace(f'identity_file = "{key}"', f'identity_file = "{public_key}"')
    path.write_text(raw, encoding="utf-8")
    config = load_config(path)

    class Provider:
        def ssh_options(self, target):
            assert target.identity_file == public_key
            return ()

    monkeypatch.setattr(gateway, "select_agent", lambda *_: str(tmp_path / "agent.sock"))
    monkeypatch.setattr(gateway, "create_credential_provider", lambda *_args, **_kwargs: Provider())
    options = gateway.build_target_connection_options(
        config, "test-default", frontend_agent_socket=None
    )
    assert options["client_keys"] == []
    assert options["agent_path"] == str(tmp_path / "agent.sock")
    assert options["agent_identities"] == [str(public_key)]
    assert options["known_hosts"] == str(known_hosts)


@pytest.mark.parametrize(
    "options,host,port,expected",
    [
        ({}, "127.0.0.1", 8080, True),
        ({"permitlisten": ["localhost:8080"]}, "", 8080, True),
        ({"permitlisten": ["localhost:8080"]}, "127.0.0.1", 8080, False),
        ({"permitlisten": ["*:8080"]}, "0.0.0.0", 8080, True),
        ({"permitlisten": ["[::1]:8080"]}, "::1", 8080, True),
        ({"permitlisten": ["localhost:8080"]}, "localhost", 8081, False),
        ({"permitlisten": ["localhost:8080"]}, "localhost", 0, False),
    ],
)
def test_permitlisten_patterns(options, host, port, expected):
    assert gateway._permit_listen(FakeConnection(options=options), host, port) is expected


def test_no_port_forwarding_blocks_direct_and_remote_requests(configured):
    _, config, _, _ = configured

    async def run():
        server = gateway.GatewaySSHServer(config, "test-default", "hubuser", Path("/tmp/xauth"))
        server.connection = FakeConnection(allowed=False)
        assert await server.connection_requested("127.0.0.1", 80, "127.0.0.1", 50000) is False
        assert await server.unix_connection_requested("/run/test.sock") is False
        assert await server.server_requested("localhost", 8080) is False
        assert await server.unix_server_requested("/run/remote.sock") is False

    asyncio.run(run())


def test_direct_tcp_and_streamlocal_channels_reuse_target_connection(configured):
    _, config, _, _ = configured
    target = object()

    async def run():
        server = gateway.GatewaySSHServer(config, "test-default", "hubuser", Path("/tmp/xauth"))

        async def get_target():
            return target

        server._get_target_connection = get_target
        server.connection = FakeConnection()
        assert await server.connection_requested("host.internal", 443, "127.0.0.1", 50000) is target
        assert await server.unix_connection_requested("/run/service.sock") is target

    asyncio.run(run())


def test_remote_tcp_forward_is_created_on_target_and_forwarded_back(configured):
    _, config, _, _ = configured

    class FakeTarget:
        def __init__(self):
            self.factory = None
            self.args = None
            self.listener = FakeListener(4666)

        async def start_server(self, factory, host, port, *, encoding=None):
            self.factory = factory
            self.args = (host, port, encoding)
            return self.listener

    async def run():
        server = gateway.GatewaySSHServer(config, "test-default", "hubuser", Path("/tmp/xauth"))
        front = FakeConnection()
        target = FakeTarget()
        server.connection = front

        async def get_target():
            return target

        server._get_target_connection = get_target
        result = await server.server_requested("", 0)
        assert result is target.listener
        assert target.args == ("", 0, None)

        handler = target.factory("198.51.100.7", 51000)
        incoming_reader = asyncio.StreamReader()
        incoming_reader.feed_data(b"from-target")
        incoming_reader.feed_eof()
        incoming_writer = FakeWriter()
        await handler(incoming_reader, incoming_writer)

        assert front.opened
        args, kwargs = front.opened[0]
        assert args == ("", 4666, "198.51.100.7", 51000)
        assert kwargs == {"encoding": None}
        assert incoming_writer.closed

    asyncio.run(run())


def test_remote_streamlocal_forward_is_created_on_target(configured):
    _, config, _, _ = configured

    class FakeTarget:
        def __init__(self):
            self.factory = None
            self.path = None
            self.listener = FakeListener()

        async def start_unix_server(self, factory, path, *, encoding=None):
            self.factory = factory
            self.path = (path, encoding)
            return self.listener

    async def run():
        server = gateway.GatewaySSHServer(config, "test-default", "hubuser", Path("/tmp/xauth"))
        front = FakeConnection()
        target = FakeTarget()
        server.connection = front

        async def get_target():
            return target

        server._get_target_connection = get_target
        result = await server.unix_server_requested("/run/remote.sock")
        assert result is target.listener
        assert target.path == ("/run/remote.sock", None)

        handler = target.factory()
        incoming_reader = asyncio.StreamReader()
        incoming_reader.feed_data(b"unix-data")
        incoming_reader.feed_eof()
        incoming_writer = FakeWriter()
        await handler(incoming_reader, incoming_writer)

        assert front.opened
        assert front.opened[0][0] == ("/run/remote.sock",)
        assert front.opened[0][1] == {"encoding": None}
        assert incoming_writer.closed

    asyncio.run(run())


def test_bridge_streams_preserves_raw_bytes_and_half_closes():
    async def run():
        left_reader = asyncio.StreamReader()
        right_reader = asyncio.StreamReader()
        left_reader.feed_data(b"\x00left\xff")
        left_reader.feed_eof()
        right_reader.feed_data(b"right\x00")
        right_reader.feed_eof()
        left_writer = FakeWriter()
        right_writer = FakeWriter()

        await gateway._bridge_streams(
            left_reader, left_writer, right_reader, right_writer
        )

        assert left_writer.data == b"right\x00"
        assert right_writer.data == b"\x00left\xff"
        assert left_writer.eof and right_writer.eof
        assert left_writer.closed and right_writer.closed

    asyncio.run(run())



def test_gateway_identity_is_stable_per_transport_and_shared_by_channels(
    configured, tmp_path
):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )

    assert server.begin_auth("hubuser") is True
    identity = server.session_identity
    assert identity.mode == "create"
    assert len(identity.session_id) == 32

    # Repeated authentication callbacks for the same SSH transport must not
    # mint a second ID.
    assert server.begin_auth("hubuser") is True
    assert server.session_identity is identity

    # Each Shell channel on this transport selects the same Runtime.
    first_channel = server.session_requested()
    second_channel = server.session_requested()
    assert isinstance(first_channel, gateway.GatewaySSHSession)
    assert isinstance(second_channel, gateway.GatewaySSHSession)
    assert first_channel.gateway.session_identity is identity
    assert second_channel.gateway.session_identity is identity

    # A new SSH transport gets a different CREATE identity.
    other_transport = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "other-Xauthority"
    )
    other_transport.begin_auth("hubuser")
    assert other_transport.session_identity.session_id != identity.session_id


def test_gateway_identity_modes_and_username_switch_rejection(configured, tmp_path):
    _, config, _, _ = configured
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"

    resume = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "resume-Xauthority"
    )
    assert resume.begin_auth(f"hubuser+{session_id}") is True
    assert resume.public_key_auth_supported() is True
    assert resume.session_identity.mode == "resume"
    assert resume.session_identity.session_id == session_id

    shared = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "shared-Xauthority"
    )
    assert shared.begin_auth("hubuser+shared") is True
    assert shared.public_key_auth_supported() is True
    assert shared.session_identity.mode == "shared"
    assert shared.session_identity.runtime_name == "test-default"

    invalid = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "invalid-Xauthority"
    )
    assert invalid.begin_auth("other-user") is True
    assert invalid.public_key_auth_supported() is False
    assert invalid.session_requested() is False

    # A username change on an already established transport cannot change its
    # Session identity, even if the replacement username is otherwise valid.
    assert resume.begin_auth("hubuser+shared") is True
    assert resume.public_key_auth_supported() is False
    assert resume.session_requested() is False


def test_shell_child_environment_receives_transport_identity_only_for_shell(
    configured, tmp_path
):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )
    server.begin_auth("hubuser")
    identity = server.session_identity

    class Channel:
        def get_environment(self):
            return {
                "SSH_HUB_SESSION_MODE": "resume",
                "SSH_HUB_RUNTIME_SESSION": "attacker-controlled",
                "SSH_HUB_SESSION_ID": "attacker-controlled",
                "LANG": "C.UTF-8",
            }

        def get_agent_path(self):
            return None

        def get_x11_display(self):
            return None

        def get_extra_info(self, name):
            return None

    session = gateway.GatewaySSHSession(server)
    session.channel = Channel()
    session.kind = "shell"
    session._pty = True
    session._tty_name = "/dev/pts/5"
    session.term_type = "xterm"
    env = session._child_environment()
    assert env["SSH_HUB_ALLOWED_USER"] == "hubuser"
    assert env["SSH_HUB_SESSION_MODE"] == "create"
    assert env["SSH_HUB_RUNTIME_SESSION"] == identity.runtime_name
    assert env["SSH_HUB_SESSION_ID"] == identity.session_id

    session.kind = "exec"
    env = session._child_environment()
    assert "SSH_HUB_ALLOWED_USER" not in env
    assert "SSH_HUB_SESSION_MODE" not in env
    assert "SSH_HUB_RUNTIME_SESSION" not in env
    assert "SSH_HUB_SESSION_ID" not in env


def test_session_request_dispatch_accepts_only_shell_exec_and_sftp(configured, tmp_path):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(config, "test-default", "hubuser", tmp_path / "Xauthority")
    server.begin_auth("hubuser+shared")

    session = server.session_requested()
    assert isinstance(session, gateway.GatewaySSHSession)
    assert session.pty_requested("xterm-256color", (120, 40, 0, 0), {})
    assert session.shell_requested() is True

    no_pty = server.session_requested()
    assert no_pty.shell_requested() is False

    sftp = server.session_requested()
    assert sftp.subsystem_requested("sftp") is True

    other = server.session_requested()
    assert other.subsystem_requested("exec") is False

    pty_sftp = server.session_requested()
    assert pty_sftp.pty_requested("xterm", (80, 24, 0, 0), {})
    assert pty_sftp.subsystem_requested("sftp") is False


def test_child_environment_preserves_empty_exec_and_channel_metadata(configured, tmp_path):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(config, "test-default", "hubuser", tmp_path / "Xauthority")

    class Channel:
        def get_environment(self):
            return {"LANG": "zh_CN.UTF-8", "UNTRUSTED": "ignored"}

        def get_agent_path(self):
            return "/tmp/agent.sock"

        def get_x11_display(self):
            return "localhost:10.0"

        def get_extra_info(self, name):
            return {
                "peername": ("192.0.2.50", 55000),
                "sockname": ("192.0.2.1", 2201),
            }.get(name)

    session = gateway.GatewaySSHSession(server)
    session.channel = Channel()
    session.kind = "exec"
    session.command = ""
    session._pty = True
    session.term_type = "xterm-256color"
    session._tty_name = "/dev/pts/8"

    env = session._child_environment()
    assert env["SSH_ORIGINAL_COMMAND"] == ""
    assert env["SSH_TTY"] == "/dev/pts/8"
    assert env["TERM"] == "xterm-256color"
    assert env["LANG"] == "zh_CN.UTF-8"
    assert "UNTRUSTED" not in env
    assert env["SSH_AUTH_SOCK"] == "/tmp/agent.sock"
    assert env["DISPLAY"] == "localhost:10.0"
    assert env["XAUTHORITY"] == str(tmp_path / "Xauthority")
    assert env["SSH_HUB_X11_FORWARDING"] == "1"
    assert env["SSH_CONNECTION"] == "192.0.2.50 55000 192.0.2.1 2201"
    assert env["SSH_CLIENT"] == "192.0.2.50 55000 2201"


@pytest.mark.parametrize("dynamic_dtach", [False, True])
def test_run_sets_ssh_tty_after_allocating_the_pty(
    configured, monkeypatch, tmp_path, dynamic_dtach
):
    _, config, _, _ = configured
    if dynamic_dtach:
        config = replace(config, session_backend=replace(config.session_backend, kind="dtach"))
    server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )

    if dynamic_dtach:
        server.begin_auth("hubuser")
    monkeypatch.setenv("SSH_HUB_CREATE_FD", "untrusted")

    class Channel:
        def get_environment(self):
            return {}

        def get_agent_path(self):
            return None

        def get_x11_display(self):
            return None

        def get_extra_info(self, name):
            return None

        def write(self, data):
            pass

        def write_stderr(self, data):
            pass

        def exit(self, status):
            self.exit_status = status

        def exit_with_signal(self, signal_name):
            self.exit_signal = signal_name

    session = gateway.GatewaySSHSession(server)
    session.channel = Channel()
    session.kind = "shell"
    session._pty = True
    session.term_type = "xterm-256color"
    session.term_size = (100, 30, 0, 0)

    captured = {}

    class Process:
        returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

    async def fake_create_subprocess_exec(*argv, **kwargs):
        stdin = kwargs["stdin"]
        captured["env"] = kwargs["env"]
        if dynamic_dtach:
            # Exercise a real child inheriting the same file description.
            import subprocess
            import sys
            fd, = kwargs["pass_fds"]
            assert str(fd) == kwargs["env"]["SSH_HUB_CREATE_FD"]
            captured["token"] = subprocess.check_output(
                [sys.executable, "-c", f"import os; os.write(1, os.read({fd}, 1))"],
                pass_fds=(fd,),
            ).strip()
        else:
            assert "SSH_HUB_CREATE_FD" not in kwargs["env"]
        captured["tty_name"] = gateway.os.ttyname(stdin)
        captured["stdin_isatty"] = gateway.os.isatty(stdin)
        captured["stdout_isatty"] = gateway.os.isatty(kwargs["stdout"])
        captured["stderr_isatty"] = gateway.os.isatty(kwargs["stderr"])
        return Process()

    async def fake_pty_streams(master):
        reader = asyncio.StreamReader()
        reader.feed_eof()
        return reader, FakeWriter()

    monkeypatch.setattr(
        gateway.asyncio, "create_subprocess_exec", fake_create_subprocess_exec
    )
    monkeypatch.setattr(session, "_pty_streams", fake_pty_streams)

    asyncio.run(session._run())

    assert captured["stdin_isatty"] is True
    assert captured["stdout_isatty"] is True
    assert captured["stderr_isatty"] is True
    assert captured["env"]["SSH_TTY"] == captured["tty_name"]
    assert captured["env"]["SSH_TTY"] == session._tty_name
    assert captured["env"]["TERM"] == "xterm-256color"
    assert session.channel.exit_status == 0
    if dynamic_dtach:
        assert captured["token"] == b"1"
        assert gateway.os.read(int(captured["env"]["SSH_HUB_CREATE_FD"]), 1) == b""
        server.connection_lost(None)


def test_check_gateway_validates_hub_key_and_target_trust(configured, tmp_path):
    path, _, _, _ = configured
    authorized_keys = tmp_path / "authorized_keys"
    authorized_keys.write_text("ssh-ed25519 AAAATEST windows\n", encoding="utf-8")
    authorized_keys.chmod(0o600)
    host_key = tmp_path / "hub_host_key"
    host_key.write_text("test-only-private-key", encoding="utf-8")
    host_key.chmod(0o600)

    raw = path.read_text(encoding="utf-8")
    raw = raw.replace(
        'authorized_keys_file = "authorized_keys"',
        f'authorized_keys_file = "{authorized_keys}"',
    )
    raw = raw.replace(
        'listen_host = "127.0.0.1"',
        'listen_hosts = ["192.168.7.21", "10.144.144.4"]',
    )
    raw = raw.replace("logging = true", "logging = true\nlisten_port = 2201")
    path.write_text(raw, encoding="utf-8")
    config = load_config(path)

    gateway.check_gateway(config, "test-default", host_key)

    host_key.chmod(0o644)
    with pytest.raises(gateway.GatewayError, match="mode 0600"):
        gateway.check_gateway(config, "test-default", host_key)


def test_target_ssh_connection_is_lazy_cached_and_closed(
    configured, monkeypatch
):
    _, config, _, _ = configured
    calls = []

    class TargetConnection:
        def __init__(self):
            self.closed = False
            self.closed_event = asyncio.Event()

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True
            self.closed_event.set()

        async def wait_closed(self):
            await self.closed_event.wait()

    target = TargetConnection()

    async def fake_connect(**kwargs):
        calls.append(kwargs)
        return target

    monkeypatch.setattr(gateway, "build_target_connection_options", lambda *_args, **_kwargs: {"host": "target"})
    monkeypatch.setattr(gateway.asyncssh, "connect", fake_connect)

    async def run():
        server = gateway.GatewaySSHServer(config, "test-default", "hubuser", Path("/tmp/xauth"))
        server.connection = FakeConnection()
        first = await server._get_target_connection()
        second = await server._get_target_connection()
        assert first is target
        assert second is target
        assert len(calls) == 1
        server.connection_lost(None)
        assert target.closed

    asyncio.run(run())


def test_target_transport_loss_closes_frontend_connection(configured, monkeypatch):
    _, config, _, _ = configured
    target = None

    class TargetConnection:
        def __init__(self):
            self.closed_event = asyncio.Event()
            self.closed = False

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True
            self.closed_event.set()

        async def wait_closed(self):
            await self.closed_event.wait()

    async def fake_connect(**kwargs):
        return target

    monkeypatch.setattr(
        gateway, "build_target_connection_options",
        lambda *_args, **_kwargs: {"host": "target"},
    )
    monkeypatch.setattr(gateway.asyncssh, "connect", fake_connect)

    async def run():
        nonlocal target
        target = TargetConnection()
        server = gateway.GatewaySSHServer(
            config, "test-default", "hubuser", Path("/tmp/xauth")
        )
        front = FakeConnection()
        server.connection = front
        await server._get_target_connection()
        target.close()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert front.closed is True

    asyncio.run(run())


def test_session_channel_forced_command_key_is_rejected(configured, tmp_path):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )
    server.begin_auth("hubuser+shared")
    server.connection = FakeConnection(options={"command": "/bin/false"})
    assert server.session_requested() is False


def test_restrict_authorized_key_disables_pty_forwarding_agent_and_x11(
    configured, tmp_path
):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )
    server.begin_auth("hubuser+shared")
    server.connection = FakeConnection(options={"restrict": True})

    async def run():
        assert await server.connection_requested(
            "127.0.0.1", 80, "127.0.0.1", 50000
        ) is False
        assert await server.unix_connection_requested("/run/test.sock") is False
        assert await server.server_requested("localhost", 8080) is False
        assert await server.unix_server_requested("/run/remote.sock") is False

    asyncio.run(run())

    session = server.session_requested()
    assert session.pty_requested("xterm", (80, 24, 0, 0), {}) is False

    class Channel:
        def get_environment(self):
            return {}

        def get_agent_path(self):
            return "/tmp/agent.sock"

        def get_x11_display(self):
            return "localhost:10.0"

        def get_extra_info(self, name):
            return None

    session.channel = Channel()
    session.kind = "exec"
    session.command = "id"
    env = session._child_environment()
    assert "SSH_AUTH_SOCK" not in env
    assert env["SSH_HUB_AGENT_DISABLED"] == "1"
    assert "DISPLAY" not in env
    assert "XAUTHORITY" not in env
    assert "SSH_HUB_X11_FORWARDING" not in env


def _multi_address_gateway_config(configured):
    path, _, _, _ = configured
    raw = path.read_text(encoding="utf-8").replace(
        'listen_host = "127.0.0.1"',
        'listen_hosts = ["192.168.7.21", "10.144.144.4"]',
    )
    raw = raw.replace("logging = true", "logging = true\nlisten_port = 2201")
    path.write_text(raw, encoding="utf-8")
    return load_config(path)


def test_gateway_binds_same_session_port_on_every_configured_address(
    configured, monkeypatch, tmp_path
):
    config = _multi_address_gateway_config(configured)
    calls = []
    listeners = []

    class Listener:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    async def fake_listen(host, port, **kwargs):
        calls.append((host, port, kwargs))
        listener = Listener()
        listeners.append(listener)
        return listener

    monkeypatch.setattr(gateway, "check_gateway", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway, "_secure_directory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway.asyncssh, "listen", fake_listen)

    asyncio.run(gateway.serve_gateway(config, "test-default", tmp_path / "host_key"))

    assert [(host, port) for host, port, _ in calls] == [
        ("192.168.7.21", 2201),
        ("10.144.144.4", 2201),
    ]
    assert len(listeners) == 2
    assert all(listener.closed for listener in listeners)


def test_gateway_closes_first_listener_if_later_address_bind_fails(
    configured, monkeypatch, tmp_path
):
    config = _multi_address_gateway_config(configured)
    first_listener = None

    class Listener:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

    async def fake_listen(host, port, **kwargs):
        nonlocal first_listener
        if host == "10.144.144.4":
            raise OSError("second address unavailable")
        first_listener = Listener()
        return first_listener

    monkeypatch.setattr(gateway, "check_gateway", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway, "_secure_directory", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(gateway.asyncssh, "listen", fake_listen)

    with pytest.raises(OSError, match="second address unavailable"):
        asyncio.run(gateway.serve_gateway(config, "test-default", tmp_path / "host_key"))

    assert first_listener is not None
    assert first_listener.closed


def test_same_session_id_resumes_same_runtime_across_listener_addresses(
    configured, tmp_path
):
    config = _multi_address_gateway_config(configured)
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"

    # Each listener accepts a separate SSH transport, but both instantiate
    # the gateway for the same configured Session.
    lan_server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "lan-Xauthority"
    )
    easytier_server = gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "easytier-Xauthority"
    )

    username = f"hubuser+{session_id}"
    assert lan_server.begin_auth(username) is True
    assert easytier_server.begin_auth(username) is True
    assert lan_server.session_identity.mode == "resume"
    assert easytier_server.session_identity.mode == "resume"
    assert lan_server.session_identity.runtime_name == (
        easytier_server.session_identity.runtime_name
    )


@pytest.fixture
def sh_b01_server(configured, tmp_path):
    _, config, _, _ = configured
    server = gateway.GatewaySSHServer(config, "test-default", "hubuser", tmp_path / "xauth")
    server.begin_auth("hubuser+shared")
    return server


def _open_test_channel(server, kind, *, pty=False, modes=None):
    session = server.session_requested()
    session.connection_made(Mock(
        get_environment=lambda: {}, get_agent_path=lambda: None,
        get_x11_display=lambda: None, get_extra_info=lambda name: None,
    ))
    if pty:
        assert session.pty_requested("xterm", (80, 24, 0, 0), modes or {})
    if kind == "shell":
        assert session.shell_requested()
    elif kind == "exec":
        assert session.exec_requested("test-command")
    else:
        assert kind == "sftp" and session.subsystem_requested("sftp")
    return session


# The child stands in for the *Hub dispatcher*. A signal caught by this
# probe is a local delivery, even if the client's channel otherwise survives.
# The pre-attach case retains the PTY modes established by Gateway, before an
# attach client enters raw mode. Neither case pretends to run the target sshd.
_PTY_INPUT_PROBE = r"""
import os, signal, sys, tty
def local_interrupt(signum, frame):
    os.write(1, b'LOCAL-INT\n')
signal.signal(signal.SIGINT, local_interrupt)
if sys.argv[1] == 'attached-raw':
    tty.setraw(0)
os.write(1, b'READY\n')
data = bytearray()
while True:
    char = os.read(0, 1)
    if char == b'!' or not char:
        break
    data.extend(char)
os.write(1, b'INPUT=' + data.hex().encode() + b'\n')
"""


@pytest.mark.parametrize("phase", ["before-attach-raw", "attached-raw"])
@pytest.mark.parametrize("events", [
    pytest.param((b"\x03",), id="etx-only"),
    pytest.param(("INT",), id="int-only"),
    pytest.param((b"\x03", "INT"), id="etx-then-int"),
    pytest.param(("INT", b"\x03"), id="int-then-etx"),
    pytest.param((b"\x03", b"\x03"), id="two-keypresses"),
])
def test_sh_b01_ctrl_c_destination(sh_b01_server, monkeypatch, phase, events):
    _check_local_pty_input(sh_b01_server, monkeypatch, phase, events)


def test_sh_b01_raw_attach_preserves_terminal_keys_and_paste(sh_b01_server, monkeypatch):
    events = (b"\x1a\x1c\x04\x0c", b"\x1b[A\x1b[B", b"\x1b[200~",
              "中文".encode(), b"\x1b[201~")
    _check_local_pty_input(sh_b01_server, monkeypatch, "attached-raw", events)


def test_sh_b02_windterm_interrupts_foreground_job_and_keeps_shell(sh_b01_server, monkeypatch):
    # Use separate PTYs as the real attach and target do. The second one has
    # its own line discipline, controlling terminal, Bash and foreground job.
    relay = "import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))"
    shell = 'stty -echo; export PS1=B02-prompt HISTFILE=/dev/null; exec bash --norc --noediting -i'

    async def run():
        session = _open_test_channel(sh_b01_server, "shell", pty=True)
        output = bytearray()
        prompt = asyncio.Event()
        job_ready = asyncio.Event()
        prompt_returned = asyncio.Event()

        def receive(data):
            output.extend(data)
            if b"B02-prompt" in output:
                prompt.set()
            if b"JOB_READY" in output:
                job_ready.set()
            if output.count(b"B02-prompt") >= 2:
                prompt_returned.set()

        session.channel.write.side_effect = receive
        spawn = asyncio.create_subprocess_exec

        async def spawn_relay(*argv, **kwargs):
            assert "gateway-dispatch" in argv
            return await spawn(sys.executable, "-c", relay, "bash", "-c", shell, **kwargs)

        monkeypatch.setattr(gateway.asyncio, "create_subprocess_exec", spawn_relay)
        session.session_started()
        try:
            await asyncio.wait_for(prompt.wait(), 5)
            session.data_received(b"mark=$$; sh -c 'echo JOB_READY; exec sleep 30'\n", None)
            await asyncio.wait_for(job_ready.wait(), 5)
            session.signal_received("INT")
            session.data_received(b"\x03", None)
            await asyncio.wait_for(prompt_returned.wait(), 5)
            session.data_received(b"echo JOB_STATUS=$? SAME_SHELL=$(( $$ == mark )); exit 0\n", None)
            await asyncio.wait_for(asyncio.shield(session._task), 5)
            assert b"JOB_STATUS=130 SAME_SHELL=1" in output, bytes(output)
            session.channel.exit.assert_called_once_with(0)
        finally:
            if not session._task.done():
                session.connection_lost(None)
                await asyncio.gather(session._task, return_exceptions=True)

    asyncio.run(run())


def _check_local_pty_input(sh_b01_server, monkeypatch, phase, events):
    async def run():
        # Disable input echo to keep the output exclusively probe-generated.
        session = _open_test_channel(
            sh_b01_server, "shell", pty=True, modes={gateway.asyncssh.PTY_ECHO: 0}
        )
        ready = asyncio.Event()
        output = bytearray()

        def receive(data):
            output.extend(data)
            if b"READY\n" in output.replace(b"\r\n", b"\n"):
                ready.set()

        session.channel.write.side_effect = receive
        spawn = asyncio.create_subprocess_exec

        async def spawn_probe(*argv, **kwargs):
            assert "gateway-dispatch" in argv
            return await spawn(sys.executable, "-c", _PTY_INPUT_PROBE, phase, **kwargs)

        monkeypatch.setattr(gateway.asyncio, "create_subprocess_exec", spawn_probe)
        session.session_started()
        try:
            await asyncio.wait_for(ready.wait(), 5)
            for event in events:
                if isinstance(event, bytes):
                    session.data_received(event, None)
                else:
                    session.signal_received(event)
            # Terminate a canonical input line too, without sending SSH EOF.
            session.data_received(b"!\n", None)
            await asyncio.wait_for(asyncio.shield(session._task), 5)
        finally:
            if not session._task.done():
                session.connection_lost(None)
                await asyncio.gather(session._task, return_exceptions=True)

        lines = bytes(output).splitlines()
        expected = b"".join(event for event in events if isinstance(event, bytes))
        assert b"LOCAL-INT" not in lines, (
            f"{phase}: local dispatcher received SIGINT; probe output {lines!r}"
        )
        assert b"INPUT=" + expected.hex().encode() in lines, (
            f"{phase}: terminal input changed before the downstream client: {lines!r}"
        )
        session.channel.exit.assert_called_once_with(0)

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "pty", "payload"), [
    pytest.param("shell", True, b"\x1a\x1c\x04\x0c\x1b[A\x1b[B", id="terminal-keys"),
    pytest.param("exec", True, b"\x03\x1a\x04", id="exec-pty"),
    pytest.param("exec", False, b"\x00\x03\x04\xff", id="exec-pipe"),
    pytest.param("sftp", False, b"\x00\x00\x00\x05\x01\x00\x00\x00\x03", id="sftp-init"),
])
def test_sh_b01_data_then_channel_eof(sh_b01_server, kind, pty, payload):
    async def run():
        session = _open_test_channel(sh_b01_server, kind, pty=pty)
        session._terminate_process = AsyncMock()
        session._pty_veof = b"\x05"  # Detect a hardcoded Ctrl-D on PTY Exec.
        writer = FakeWriter()
        # Data can arrive before the dispatcher has started consuming input.
        session.data_received(payload[:2], None)
        session.data_received(payload[2:], None)
        assert session.eof_received()
        assert session.eof_received()
        session.data_received(b"late", None)
        await asyncio.wait_for(session._pump_input(writer, is_pty=pty), 2)
        assert writer.data == payload + (b"\x05" if kind == "exec" and pty else b"")
        assert writer.closed == (not pty)
        if kind == "shell":
            session._terminate_process.assert_awaited_once()
        else:
            session._terminate_process.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(("kind", "pty", "name"), [
    ("shell", True, "TERM"), ("exec", True, "INT"), ("exec", False, "TERM"),
    ("sftp", False, "INT"), ("shell", True, "UNKNOWN"),
])
def test_sh_b01_protocol_signal_never_targets_local_group(
    sh_b01_server, monkeypatch, kind, pty, name
):
    session = _open_test_channel(sh_b01_server, kind, pty=pty)
    kill_group = Mock()
    monkeypatch.setattr(gateway.os, "killpg", kill_group)
    session.signal_received(name)  # Before spawn
    session._process = Mock(pid=12345, returncode=None)
    session.signal_received(name)  # Dispatcher running
    assert not kill_group.call_args_list, (
        f"{kind}: SSH {name} targeted a Hub-local process group: {kill_group.call_args_list}"
    )


def test_sh_b01_resize_updates_only_the_addressed_pty(sh_b01_server, monkeypatch):
    sessions = [_open_test_channel(sh_b01_server, "shell", pty=True) for _ in range(2)]

    with ExitStack() as cleanup:
        for session in sessions:
            master, slave = os.openpty()
            cleanup.callback(os.close, master)
            cleanup.callback(os.close, slave)
            session._pty_master = master
            session._process = Mock(pid=12345)
        first, second = sessions
        old_size = termios.tcgetwinsize(second._pty_master)
        kill_group = Mock()
        monkeypatch.setattr(gateway.os, "killpg", kill_group)
        first.terminal_size_changed(132, 44, 0, 0)
        assert termios.tcgetwinsize(first._pty_master) == (44, 132)
        assert termios.tcgetwinsize(second._pty_master) == old_size
        assert not kill_group.called, "resize explicitly signalled the dispatcher group"


def test_sh_b01_break_without_downstream_break_support(sh_b01_server, monkeypatch):
    session = _open_test_channel(sh_b01_server, "shell", pty=True)
    # Standalone PTY, no target channel or downstream BREAK implementation.
    master, slave = os.openpty()
    kill_group = Mock()
    monkeypatch.setattr(gateway.os, "killpg", kill_group)
    try:
        session._pty_master = master
        accepted = session.break_received(500)
        kill_group.assert_not_called()
        assert not accepted, "local PTY success was reported as target BREAK support"
    finally:
        os.close(master)
        os.close(slave)


def test_sh_b01_channel_close_leaves_sibling_active(sh_b01_server):
    async def run():
        shell = _open_test_channel(sh_b01_server, "shell", pty=True)
        sftp = _open_test_channel(sh_b01_server, "sftp")
        shell._process = Mock(returncode=None)
        detached = asyncio.Event()

        async def cleanup_shell():
            detached.set()

        shell._terminate_process = cleanup_shell
        sftp._terminate_process = AsyncMock()
        shell.connection_lost(None)
        await asyncio.wait_for(detached.wait(), 2)
        writer = FakeWriter()
        sftp.data_received(b"\x00\x03\x04\xff", None)
        assert sftp.eof_received()
        await asyncio.wait_for(sftp._pump_input(writer, is_pty=False), 2)
        assert writer.data == b"\x00\x03\x04\xff"
        sftp._terminate_process.assert_not_awaited()
        assert not sh_b01_server._closed

    asyncio.run(run())


@asynccontextmanager
async def _exec_hops(configured, target_server, *, trust_target=True, sftp_factory=None):
    """Real client -> Gateway -> target with distinct keys and pinned target host."""
    path, config, identity, known_hosts = configured
    target_host, hub_host, login, target_key = [
        asyncssh.generate_private_key("ssh-ed25519") for _ in range(4)
    ]
    identity.write_bytes(target_key.export_private_key())
    identity.chmod(0o600)
    auth = config.client_auth.authorized_keys_file
    auth.write_bytes(login.export_public_key())
    target_auth = identity.with_name("target_authorized")
    target_auth.write_bytes(target_key.export_public_key())
    async with AsyncExitStack() as stack:
        target = await stack.enter_async_context(asyncssh.listen(
            "127.0.0.1", 0, server_factory=target_server, server_host_keys=[target_host],
            authorized_client_keys=str(target_auth), encoding=None, line_editor=False,
            rdns_lookup=False, sftp_factory=sftp_factory,
        ))
        # The SFTP OpenSSH dispatcher also reads this config in a subprocess.
        path.write_text(path.read_text().replace('host = "192.0.2.10"', 'host = "127.0.0.1"')
                        .replace("port = 22\n", f"port = {target.get_port()}\n"))
        config = load_config(path)
        host = config.targets["test"]
        key = target_host if trust_target else hub_host
        known_hosts.write_bytes(f"[127.0.0.1]:{host.port} ".encode() + key.export_public_key())
        hub = await stack.enter_async_context(asyncssh.listen(
            "127.0.0.1", 0, server_host_keys=[hub_host], authorized_client_keys=str(auth),
            server_factory=lambda: gateway.GatewaySSHServer(
                config, "test-default", "hubuser", identity.with_name("Xauthority")
            ), encoding=None, line_editor=False, rdns_lookup=False,
        ))
        yield await stack.enter_async_context(asyncssh.connect(
            "127.0.0.1", port=hub.get_port(), username="hubuser+shared", client_keys=[login],
            known_hosts=([hub_host.convert_to_public()], [], []), config=None, encoding=None,
        ))


def test_sh_b01_exec_pipe_flushes_both_outputs_after_eof(configured):
    class Target(asyncssh.SSHServerSession):
        def connection_made(self, chan):
            self.chan = chan
            self.input = bytearray()

        def exec_requested(self, command):
            return command == "test-command 'literal $quoted'"

        def data_received(self, data, datatype):
            self.input.extend(data)

        def eof_received(self):
            self.chan.write(bytes(self.input))
            self.chan.write_stderr(b"finished")
            self.chan.exit(17)
            return True

    class Server(asyncssh.SSHServer):
        def session_requested(self):
            return Target()

    async def run():
        async with _exec_hops(configured, Server) as client:
            payload = b"\x03\x04\x00\xff" * 786432
            proc = await client.create_process("test-command 'literal $quoted'")
            stdout, stderr = await proc.communicate(payload)
            assert (stdout, stderr, proc.exit_status) == (payload, b"finished", 17)

    asyncio.run(asyncio.wait_for(run(), 15))


def test_sh_b03_exec_pty_controls_after_stdin_eof_and_sibling_isolation(configured):
    events = []

    class Target(asyncssh.SSHServerSession):
        def connection_made(self, chan):
            self.chan = chan

        def pty_requested(self, term, size, modes):
            events.append(("pty", term, size, modes))
            return True

        def exec_requested(self, command):
            self.command = command
            return True

        def eof_received(self):
            self.chan.write(b"stdin ended\n")
            return True

        def terminal_size_changed(self, *size):
            events.append(("resize", size))

        def break_received(self, msec):
            events.append(("break", msec))
            return True

        def signal_received(self, name):
            events.append((self.command, name))
            if name == "TERM":
                self.chan.exit_with_signal(name, False, "target stopped", "en-US")

        def data_received(self, data, datatype):
            if self.command == "controlled":
                events.append(("data", data))
            else:
                self.chan.write(data)

    class Server(asyncssh.SSHServer):
        def session_requested(self):
            return Target()

    async def run():
        async with _exec_hops(configured, Server) as client:
            modes = {asyncssh.PTY_VINTR: 3, asyncssh.PTY_ECHO: 0}
            async with client.create_process("sibling") as sibling:
                proc = await client.create_process(
                    "controlled", term_type="xterm", term_size=(80, 24), term_modes=modes
                )
                # No downstream readiness barrier: exercise ordered setup buffering.
                proc.stdin.write(b"first")
                proc.send_signal("USR1")
                proc.stdin.write(b"second")
                proc.stdin.write_eof()
                assert await proc.stdout.readline() == b"stdin ended\n"
                proc.change_terminal_size(110, 45, 3, 4)
                proc.send_break(725)
                proc.send_signal("TERM")
                await proc.wait_closed()
                assert proc.exit_signal == ("TERM", False, "target stopped", "en-US")
                sibling.stdin.write(b"still open\n")
                assert await sibling.stdout.readline() == b"still open\n"
            assert events == [
                ("pty", "xterm", (80, 24, 0, 0), modes),
                ("data", b"first"), ("controlled", "USR1"), ("data", b"second"),
                ("resize", (110, 45, 3, 4)), ("break", 725), ("controlled", "TERM"),
            ]

    asyncio.run(asyncio.wait_for(run(), 15))


def test_sh_b03_sftp_signal_and_close_are_channel_scoped(configured, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    payload = b"\x00\xff\x03\x04" * 2048

    async def run():
        async with _exec_hops(
            configured, asyncssh.SSHServer,
            sftp_factory=lambda channel: asyncssh.SFTPServer(channel, chroot=str(root)),
        ) as client:
            async with client.start_sftp_client() as sibling:
                async with client.create_process(subsystem="sftp") as transfer:
                    transfer.send_signal("INT")
                    # Binary INIT(version=3); require a valid VERSION reply.
                    transfer.stdin.write(bytes.fromhex("00000005 01 00000003"))
                    length = int.from_bytes(await transfer.stdout.readexactly(4), "big")
                    reply = await transfer.stdout.readexactly(length)
                    assert reply[:5] == bytes.fromhex("02 00000003")
                async with sibling.open("probe.bin", "wb") as file:
                    await file.write(payload)
                async with sibling.open("probe.bin", "rb") as file:
                    assert await file.read() == payload

    asyncio.run(asyncio.wait_for(run(), 20))


def test_sh_b03_exec_agent_selection_fails_closed(sh_b01_server, monkeypatch, tmp_path):
    selector = tmp_path / "selector.pub"
    key = asyncssh.generate_private_key("ssh-ed25519")
    selector.write_bytes(key.export_public_key())
    agent = AsyncMock()
    agent.__aenter__.return_value = agent
    agent.get_keys.return_value = []
    monkeypatch.setattr(gateway, "build_target_connection_options", lambda *a, **kw: {
        "agent_path": "/test/agent", "agent_identities": [str(selector)],
    })
    monkeypatch.setattr(asyncssh, "connect_agent", Mock(return_value=agent))
    connect = Mock(side_effect=AssertionError("unexpected disk key fallback"))
    monkeypatch.setattr(asyncssh, "connect", connect)

    async def run():
        session = _open_test_channel(sh_b01_server, "exec")
        session.session_started()
        await session._task
        session.channel.exit.assert_called_once_with(255)
        agent.get_keys.assert_awaited_once_with([key.public_data])
        connect.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize(("command", "display"), [
    ("", None), ("ssh-hub-agent-refresh-v1", None), (gateway.SFTP_COMMAND, None),
    ("xterm", "localhost:10.0"),
])
def test_sh_b03_reserved_and_x11_exec_keep_dispatcher(sh_b01_server, command, display):
    async def run():
        session = sh_b01_server.session_requested()
        session.connection_made(Mock(get_x11_display=lambda: display))
        assert session.exec_requested(command)
        session._run = AsyncMock()
        session.session_started()
        await session._task
        session._run.assert_awaited_once()
        assert session._exec is None

    asyncio.run(run())


def test_sh_b03_exec_refuses_untrusted_target(configured):
    async def run():
        async with _exec_hops(configured, asyncssh.SSHServer, trust_target=False) as client:
            result = await client.run("true")
            assert result.exit_status == 255
            assert b"Host key" in result.stderr
            assert not client.is_closed()

    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.skipif(not os.getenv("SH_B01_LIVE_PORT"), reason="opt-in Windows client trace")
def test_sh_b01_live_client_trace(monkeypatch):
    """Use a separate port and real deployment credentials. Run with pytest -s.

    Set SH_B01_LIVE_PORT and optionally SH_B01_SESSION, SH_B01_CONFIG,
    SH_B01_HOST_KEY, SH_B01_SECONDS. Run as the normal Hub service account.
    The time limit ends the temporary listener. Remote shell identity/foreground
    effects are checked in the client; this assertion only verifies observation.
    """
    name = os.getenv("SH_B01_SESSION", "n2830-default")
    config = load_config(Path(os.getenv(
        "SH_B01_CONFIG", "~/.config/ssh-hub-manager/config.toml"
    )).expanduser())
    key = Path(os.getenv(
        "SH_B01_HOST_KEY", "~/.ssh/ssh-hub-manager/hub_host_ed25519"
    )).expanduser()
    port = int(os.environ["SH_B01_LIVE_PORT"])
    seconds = int(os.getenv("SH_B01_SECONDS", "180"))
    assert seconds > 0
    assert port not in {s.listen_port for s in config.sessions.values()}, (
        "choose a spare diagnostic port distinct from configured Gateway ports"
    )
    sessions = dict(config.sessions)
    sessions[name] = replace(sessions[name], listen_port=port)
    config = replace(config, sessions=sessions)
    serial = count(1)
    start = time.monotonic()
    observed_interrupt = False

    class TracedSession(gateway.GatewaySSHSession):
        def __init__(self, server):
            super().__init__(server)
            self.trace_id = next(serial)

        def trace(self, event):
            process = self._process
            flags = "-"
            if self._pty_master is not None:
                try:
                    flags = str(int(bool(termios.tcgetattr(self._pty_master)[3] & termios.ISIG)))
                except (OSError, termios.error):
                    pass
            print(
                f"SH-B01 t={time.monotonic()-start:.3f} channel={self.trace_id} "
                f"kind={self.kind} session={self.gateway.session_identity.session_id} "
                f"pid={process.pid if process else '-'} local_isig={flags} {event}",
                flush=True,
            )

        def session_started(self):
            self.trace("start")
            super().session_started()

        def data_received(self, data, datatype):
            nonlocal observed_interrupt
            if self.kind == "shell":
                etx = data.count(b"\x03")
                if etx:
                    observed_interrupt = True
                    self.trace(f"DATA etx={etx}")
            super().data_received(data, datatype)

        def signal_received(self, name):
            nonlocal observed_interrupt
            if self.kind == "shell" and name == "INT":
                observed_interrupt = True
            self.trace(f"signal={name!r}")
            super().signal_received(name)

        def eof_received(self):
            self.trace("EOF")
            return super().eof_received()

        def connection_lost(self, exc):
            self.trace("disconnect")
            super().connection_lost(exc)

        async def _run(self):
            try:
                await super()._run()
            finally:
                code = self._process.returncode if self._process else None
                self.trace(f"dispatcher_done returncode={code}")

    monkeypatch.setattr(gateway, "GatewaySSHSession", TracedSession)

    async def run():
        print(f"SH-B01 opening {name} on diagnostic port {port} for {seconds}s", flush=True)
        task = asyncio.create_task(gateway.serve_gateway(config, name, key))
        try:
            done, _ = await asyncio.wait({task}, timeout=seconds)
            if done:
                await task  # Surface bind/auth configuration errors as test failures.
                pytest.fail("diagnostic gateway stopped before the observation window ended")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert observed_interrupt, "no Shell ETX or SSH INT observed on the diagnostic port"
