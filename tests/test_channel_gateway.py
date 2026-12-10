from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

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


def test_break_request_sends_terminal_break_not_sigint(configured, tmp_path, monkeypatch):
    _, config, _, _ = configured
    calls = []
    monkeypatch.setattr(
        gateway.termios, "tcsendbreak",
        lambda fd, duration: calls.append((fd, duration)),
    )
    session = gateway.GatewaySSHSession(
        gateway.GatewaySSHServer(
            config, "test-default", "hubuser", tmp_path / "Xauthority"
        )
    )
    session._pty_master = 42
    assert session.break_received(500) is True
    assert calls == [(42, 0)]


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
