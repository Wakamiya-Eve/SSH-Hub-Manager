"""AsyncSSH protocol gateway for native SSH channel semantics.

The Hub terminates the frontend SSH transport. Ordinary exec requests use a
target-side session channel. Shell, SFTP and Hub control commands retain the
fixed dispatcher. Forwarding channels use a separate target connection.
Persistent PTY ownership remains in SessionCoordinator/SessionRuntime.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import fnmatch
import fcntl
import ipaddress
import os
import pty
import pwd
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import termios
from pathlib import Path
from typing import Any

import asyncssh

from ..agent import AGENT_REFRESH_COMMAND, select_agent, uses_agent
from ..credentials import (
    CredentialProviderError,
    create_credential_provider,
)
from ..config import load_config
from ..models import HubConfig
from ..transport import SSHTransportError, validate_known_hosts_file
from .exec_channel import ExecChannel
from .shell import GatewayError, resolve_session
from .sftp import SFTP_COMMAND
from .session_identity import (
    SessionIdentity,
    SessionIdentityError,
    parse_gateway_username,
    validate_runtime_namespaces,
)


def _secure_file(path: Path, label: str, *, private: bool = False) -> None:
    """Require a regular, readable file with a trusted owner and safe mode."""
    try:
        info = path.lstat()
    except OSError as exc:
        raise GatewayError(f"{label} is unavailable: {path}") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        raise GatewayError(f"{label} must be a readable regular file (not a symlink)")
    try:
        parent = path.parent.lstat()
    except OSError as exc:
        raise GatewayError(f"{label} parent directory is unavailable") from exc
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid not in {0, os.geteuid()} or parent.st_mode & 0o022:
        raise GatewayError(f"{label} parent directory must be trusted and not group/world writable")
    if private:
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise GatewayError(
                f"{label} must be owned by the Hub runtime user and have mode 0600 or stricter"
            )
    elif info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
        raise GatewayError(
            f"{label} must be root/runtime-owned and not group/world writable"
        )


def _secure_directory(path: Path, label: str) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = path.lstat()
    except OSError as exc:
        raise GatewayError(f"{label} is unavailable: {path}") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise GatewayError(
            f"{label} must be a private directory owned by the Hub runtime user"
        )


def check_gateway(config: HubConfig, name: str, host_key: Path) -> None:
    """Validate listener, host-key, client-key and target trust prerequisites."""
    try:
        validate_runtime_namespaces(config)
    except SessionIdentityError as exc:
        raise GatewayError(str(exc)) from exc
    session = resolve_session(config, name, allow_disabled=config.session_backend.kind == "dtach")
    if session.listen_port is None or not 1024 <= session.listen_port <= 65535:
        raise GatewayError("channel gateway requires a listen_port between 1024 and 65535")
    listen_hosts = config.hub.listen_hosts or (config.hub.listen_host,)
    for listen_host in listen_hosts:
        try:
            address = ipaddress.ip_address(listen_host)
        except ValueError as exc:
            raise GatewayError(
                f"hub listener address must be an explicit IP address: {listen_host!r}"
            ) from exc
        if "%" in str(address):
            raise GatewayError("scoped IPv6 listener addresses are not supported")
        if address.is_unspecified or address.is_multicast:
            raise GatewayError(
                "channel gateway must bind specific unicast or loopback IP addresses"
            )
    _secure_file(Path(host_key), "Hub SSH host private key", private=True)
    _secure_file(config.client_auth.authorized_keys_file, "frontend authorized_keys")
    target = config.targets[session.target]
    try:
        validate_known_hosts_file(target.known_hosts_file or config.known_hosts_file)
    except SSHTransportError as exc:
        raise GatewayError(str(exc)) from exc


def build_target_connection_options(
    config: HubConfig,
    name: str,
    *,
    frontend_agent_socket: str | None = None,
) -> dict[str, Any]:
    """Build strict AsyncSSH client options for target-side forwarding channels."""
    session = resolve_session(config, name)
    target = config.targets[session.target]
    try:
        provider_config = config.credential_providers[target.credential_provider]
        if provider_config.kind == "forwarded_agent":
            agent_path = select_agent(config, name, frontend_agent_socket)
            provider = create_credential_provider(
                provider_config.kind, agent_socket=agent_path
            )
            provider.ssh_options(target)
            client_keys: list[str] = []
            agent_identities = (
                [str(target.identity_file)] if target.identity_file is not None else None
            )
        elif provider_config.kind == "hub_local":
            provider = create_credential_provider(provider_config.kind)
            provider.ssh_options(target)
            agent_path = None
            client_keys = [str(target.identity_file)] if target.identity_file is not None else []
            agent_identities = None
        else:
            raise GatewayError("unsupported target credential provider")

        known_hosts = validate_known_hosts_file(
            target.known_hosts_file or config.known_hosts_file
        )
    except (KeyError, CredentialProviderError, SSHTransportError, OSError) as exc:
        raise GatewayError(str(exc)) from exc

    return {
        "host": target.host,
        "port": target.port,
        "username": target.user,
        "client_keys": client_keys,
        "agent_path": agent_path,
        "agent_identities": agent_identities,
        "known_hosts": str(known_hosts),
        "config": None,
        "preferred_auth": ["publickey"],
        "public_key_auth": True,
        "password_auth": False,
        "kbdint_auth": False,
        "gss_auth": False,
        "gss_kex": False,
        "host_based_auth": False,
        "connect_timeout": target.connect_timeout,
        "login_timeout": target.connect_timeout,
        "keepalive_interval": 30,
        "keepalive_count_max": 3,
        "tcp_keepalive": True,
        "encoding": None,
        # The agent is used only for Hub -> target authentication. It is not
        # forwarded a second time from the target to another SSH endpoint.
        "agent_forwarding": False,
        "x11_forwarding": False,
    }


def _key_is_restricted(connection: Any) -> bool:
    """Interpret OpenSSH's compact 'restrict' authorized_keys option."""
    return bool(connection.get_key_option("restrict"))


def _permit_listen(connection: Any, listen_host: str, listen_port: int) -> bool:
    """Enforce authorized_keys permitlisten restrictions.

    AsyncSSH enforces no-port-forwarding and permitopen. permitlisten is exposed
    as a generic key option, so this gateway enforces it before asking the
    configured target to create the remote listener.
    """
    permitted = connection.get_key_option("permitlisten")
    if not permitted:
        return True
    if isinstance(permitted, str):
        permitted = [permitted]
    requested_host = listen_host or "localhost"

    for item in permitted:
        if not isinstance(item, str):
            continue
        value = item.strip()
        if value == "*":
            return True
        if value.startswith("[") and "]:" in value:
            host_pattern, port_pattern = value[1:].rsplit("]:", 1)
        elif ":" in value:
            host_pattern, port_pattern = value.rsplit(":", 1)
        else:
            host_pattern, port_pattern = "", value

        try:
            port_matches = port_pattern == "*" or int(port_pattern) == listen_port
        except ValueError:
            port_matches = False

        if not port_matches:
            continue
        if not host_pattern:
            host_matches = requested_host.casefold() == "localhost"
        elif host_pattern == "*":
            host_matches = True
        else:
            host_matches = fnmatch.fnmatchcase(
                requested_host.casefold(), host_pattern.casefold()
            )
        if host_matches:
            return True
    return False


async def _copy_stream(reader: Any, writer: Any) -> None:
    """Copy raw bytes and propagate a half-close where the protocol supports it."""
    while True:
        data = await reader.read(65536)
        if not data:
            break
        writer.write(data)
        await writer.drain()

    write_eof = getattr(writer, "write_eof", None)
    if write_eof is not None:
        try:
            write_eof()
            await writer.drain()
            return
        except (OSError, asyncssh.Error, RuntimeError):
            pass
    writer.close()


async def _bridge_streams(
    left_reader: Any, left_writer: Any, right_reader: Any, right_writer: Any
) -> None:
    """Bridge both directions with bounded stream buffers and EOF propagation."""
    tasks = (
        asyncio.create_task(_copy_stream(left_reader, right_writer)),
        asyncio.create_task(_copy_stream(right_reader, left_writer)),
    )
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for writer in (left_writer, right_writer):
            try:
                writer.close()
            except (OSError, AttributeError):
                pass
        for writer in (left_writer, right_writer):
            wait_closed = getattr(writer, "wait_closed", None)
            if wait_closed is not None:
                try:
                    await wait_closed()
                except (OSError, asyncssh.Error, RuntimeError):
                    pass


class GatewaySSHServer(asyncssh.SSHServer):
    """One frontend SSH transport with a lazy target-side SSH transport."""

    def __init__(self, config: HubConfig, session_name: str, allowed_user: str, xauth_path: Path):
        self.config = config
        self.session_name = session_name
        self.allowed_user = allowed_user
        self.xauth_path = xauth_path
        self.connection: Any = None
        self._username: str | None = None
        # Fail closed until begin_auth() binds a validated identity to this
        # frontend SSH transport.
        self.session_identity: SessionIdentity | None = None
        self._create_token = None
        self._target_connection: Any = None
        self._target_monitor_task: asyncio.Task | None = None
        self._connect_lock = asyncio.Lock()
        self._listeners: list[Any] = []
        self._closed = False

    def connection_made(self, connection: Any) -> None:
        self.connection = connection

    def shell_create_fds(self, env: dict[str, str]) -> tuple[int, ...]:
        """Share one anonymous byte across this transport's dtach CREATE dispatchers."""
        if (self.config.session_backend.kind != "dtach" or
                env.get("SSH_HUB_SESSION_MODE") != "create"):
            return ()
        if self._closed:
            raise OSError("SSH transport closed")
        if self._create_token is None:
            token = tempfile.TemporaryFile()
            token.write(b"1")
            token.seek(0)
            self._create_token = token
        fd = self._create_token.fileno()
        env["SSH_HUB_CREATE_FD"] = str(fd)
        return (fd,)

    def connection_lost(self, exc: Exception | None) -> None:
        self._closed = True
        if self._create_token is not None:
            self._create_token.close()
            self._create_token = None
        for listener in self._listeners:
            try:
                listener.close()
            except (OSError, asyncssh.Error):
                pass
        self._listeners.clear()
        if (
            self._target_monitor_task is not None
            and self._target_monitor_task is not asyncio.current_task()
            and not self._target_monitor_task.done()
        ):
            self._target_monitor_task.cancel()
        self._target_monitor_task = None
        if self._target_connection is not None:
            self._target_connection.close()
            self._target_connection = None

    def begin_auth(self, username: str) -> bool:
        # AsyncSSH creates one server object per frontend SSH transport.
        # Keep the first username/identity bound to that transport, including
        # across repeated authentication callbacks. Never let a later auth
        # attempt switch an already selected persistent runtime.
        if self._username is not None:
            if username != self._username:
                self.session_identity = None
            return True

        self._username = username
        try:
            self.session_identity = parse_gateway_username(
                username, self.allowed_user, self.session_name
            )
        except SessionIdentityError:
            self.session_identity = None
        return True

    def public_key_auth_supported(self) -> bool:
        # The username selects a Session identity; public-key verification
        # remains the only authentication mechanism.
        return self.session_identity is not None

    def session_requested(self) -> Any:
        if self.session_identity is None:
            return False
        # A key-level forced command would bypass the fixed gateway dispatcher.
        # Refuse it rather than silently executing an unexpected Hub command.
        if self.connection is not None:
            if self.connection.get_key_option("command") is not None:
                return False
            if self.connection.get_certificate_option("force-command") is not None:
                return False
        return GatewaySSHSession(self)

    def _check_policy(self, recover: bool) -> HubConfig:
        try:
            # Only the managed dtach Dashboard edits configuration at runtime.
            # Preserve the startup credential/agent context of legacy tmux gateways.
            current = (load_config(self.config.source_path)
                       if self.config.session_backend.kind == "dtach" else self.config)
            old = self.config.sessions[self.session_name]
            session = resolve_session(current, self.session_name, allow_disabled=recover)
            if (old.listen_port != session.listen_port or old.target != session.target or
                    current.hub.listen_hosts != self.config.hub.listen_hosts or
                    current.hub.listen_host != self.config.hub.listen_host):
                raise GatewayError("listener changed")
            old_target = self.config.targets[old.target]
            target = current.targets[session.target]
            if (old_target.destination, old_target.port) != (target.destination, target.port):
                raise GatewayError("target changed")
            return current
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            raise GatewayError("channel unavailable under current configuration") from exc

    async def channel_policy(self, *, recover=False) -> HubConfig:
        return await asyncio.to_thread(self._check_policy, recover)

    async def _get_target_connection(self) -> Any:
        if self._closed or self.connection is None:
            raise asyncssh.ChannelOpenError(
                asyncssh.OPEN_CONNECT_FAILED, "Hub SSH connection is closing"
            )
        async with self._connect_lock:
            try:
                current = await self.channel_policy()
            except GatewayError as exc:
                raise asyncssh.ChannelOpenError(
                    asyncssh.OPEN_CONNECT_FAILED, "forwarding unavailable"
                ) from exc
            if (
                self._target_connection is not None
                and not self._target_connection.is_closed()
            ):
                return self._target_connection
            if self._target_monitor_task is not None and not self._target_monitor_task.done():
                self._target_monitor_task.cancel()
            self._target_monitor_task = None
            self._target_connection = None

            try:
                options = build_target_connection_options(
                    current,
                    self.session_name,
                    frontend_agent_socket=self.connection.get_agent_path(),
                )
                target_connection = await asyncssh.connect(**options)
            except (OSError, asyncssh.Error, GatewayError) as exc:
                raise asyncssh.ChannelOpenError(
                    asyncssh.OPEN_CONNECT_FAILED,
                    "configured target SSH connection failed",
                ) from exc

            if self._closed:
                target_connection.close()
                raise asyncssh.ChannelOpenError(
                    asyncssh.OPEN_CONNECT_FAILED, "Hub SSH connection closed during setup"
                )
            self._target_connection = target_connection
            self._target_monitor_task = asyncio.create_task(
                self._monitor_target_connection(target_connection)
            )
            return target_connection

    async def _monitor_target_connection(self, target_connection: Any) -> None:
        try:
            await target_connection.wait_closed()
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        if not self._closed and self._target_connection is target_connection:
            self._target_connection = None
            if self._target_monitor_task is asyncio.current_task():
                self._target_monitor_task = None
            if self.connection is not None:
                # A frontend connection must not appear healthy after its
                # target-side forwarding transport has disappeared.
                self.connection.close()

    async def connection_requested(
        self, dest_host: str, dest_port: int, orig_host: str, orig_port: int
    ) -> Any:
        # AsyncSSH tunnels this direct-tcpip channel over the target connection.
        # Destination DNS and TCP connection therefore happen on the target.
        if (
            self.connection is None
            or _key_is_restricted(self.connection)
            or not self.connection.check_key_permission("port-forwarding")
        ):
            return False
        return await self._get_target_connection()

    async def unix_connection_requested(self, dest_path: str) -> Any:
        # direct-streamlocal@openssh.com maps to the target's Unix socket.
        if (
            self.connection is None
            or _key_is_restricted(self.connection)
            or not self.connection.check_key_permission("port-forwarding")
        ):
            return False
        return await self._get_target_connection()

    async def server_requested(self, listen_host: str, listen_port: int) -> Any:
        """Map frontend tcpip-forward requests to a target-side remote listener."""
        if (
            self._closed
            or self.connection is None
            or _key_is_restricted(self.connection)
            or not self.connection.check_key_permission("port-forwarding")
            or not _permit_listen(self.connection, listen_host, listen_port)
        ):
            return False

        try:
            target = await self._get_target_connection()
            listener_ref: dict[str, Any] = {}
            listener_ready = asyncio.Event()

            def handler_factory(orig_host: str, orig_port: int):
                async def handler(reader: Any, writer: Any) -> None:
                    await listener_ready.wait()
                    listener = listener_ref.get("listener")
                    if listener is None or self._closed or self.connection is None:
                        writer.close()
                        return
                    try:
                        await self.channel_policy()
                        client_reader, client_writer = await self.connection.open_connection(
                            listen_host,
                            listener.get_port(),
                            orig_host,
                            orig_port,
                            encoding=None,
                        )
                        await _bridge_streams(
                            reader, writer, client_reader, client_writer
                        )
                    except (OSError, asyncssh.Error, GatewayError):
                        writer.close()
                return handler

            listener = await target.start_server(
                handler_factory, listen_host, listen_port, encoding=None
            )
            if listener is None:
                return False
            listener_ref["listener"] = listener
            listener_ready.set()
            if self._closed:
                listener.close()
                return False
            self._listeners.append(listener)
            return listener
        except (OSError, asyncssh.Error, GatewayError):
            return False

    async def unix_server_requested(self, listen_path: str) -> Any:
        """Map frontend streamlocal-forward requests to a target-side listener."""
        if (
            self._closed
            or self.connection is None
            or _key_is_restricted(self.connection)
            or not self.connection.check_key_permission("port-forwarding")
        ):
            return False

        try:
            target = await self._get_target_connection()

            def handler_factory():
                async def handler(reader: Any, writer: Any) -> None:
                    if self._closed or self.connection is None:
                        writer.close()
                        return
                    try:
                        await self.channel_policy()
                        client_reader, client_writer = await self.connection.open_unix_connection(
                            listen_path, encoding=None
                        )
                        await _bridge_streams(
                            reader, writer, client_reader, client_writer
                        )
                    except (OSError, asyncssh.Error, GatewayError):
                        writer.close()
                return handler

            listener = await target.start_unix_server(
                handler_factory, listen_path, encoding=None
            )
            if listener is None:
                return False
            if self._closed:
                listener.close()
                return False
            self._listeners.append(listener)
            return listener
        except (OSError, asyncssh.Error, GatewayError):
            return False


_TERM_FLAG_MODES = {
    30: (0, "IGNPAR"), 31: (0, "PARMRK"), 32: (0, "INPCK"),
    33: (0, "ISTRIP"), 34: (0, "INLCR"), 35: (0, "IGNCR"),
    36: (0, "ICRNL"), 37: (0, "IUCLC"), 38: (0, "IXON"), 39: (0, "IXANY"),
    40: (0, "IXOFF"), 41: (0, "IMAXBEL"), 42: (0, "IUTF8"),
    50: (3, "ISIG"), 51: (3, "ICANON"), 53: (3, "ECHO"),
    54: (3, "ECHOE"), 55: (3, "ECHOK"), 56: (3, "ECHONL"),
    52: (3, "XCASE"), 57: (3, "NOFLSH"), 58: (3, "TOSTOP"), 59: (3, "IEXTEN"),
    60: (3, "ECHOCTL"), 61: (3, "ECHOKE"), 62: (3, "PENDIN"),
    70: (1, "OPOST"), 72: (1, "ONLCR"), 73: (1, "OCRNL"),
    71: (1, "OLCUC"), 74: (1, "ONOCR"), 75: (1, "ONLRET"), 90: (2, "CS7"),
    91: (2, "CS8"), 92: (2, "PARENB"), 93: (2, "PARODD"),
}
_TERM_CC_MODES = {
    1: "VINTR", 2: "VQUIT", 3: "VERASE", 4: "VKILL", 5: "VEOF",
    6: "VEOL", 7: "VEOL2", 8: "VSTART", 9: "VSTOP", 10: "VSUSP", 11: "VDSUSP",
    12: "VREPRINT", 13: "VWERASE", 14: "VLNEXT", 15: "VFLUSH",
    16: "VSWTC", 17: "VSTATUS", 18: "VDISCARD",
}


def _apply_terminal_modes(fd: int, modes: dict[int, int]) -> None:
    if not modes:
        return
    try:
        attrs = termios.tcgetattr(fd)
        for opcode, (index, name) in _TERM_FLAG_MODES.items():
            if opcode not in modes or not hasattr(termios, name):
                continue
            flag = getattr(termios, name)
            if modes[opcode]:
                attrs[index] |= flag
            else:
                attrs[index] &= ~flag
        for opcode, name in _TERM_CC_MODES.items():
            if opcode not in modes or not hasattr(termios, name):
                continue
            index = getattr(termios, name)
            attrs[6][index] = bytes([modes[opcode] & 0xFF])
        for opcode, index in ((128, 4), (129, 5)):
            if opcode in modes:
                speed = getattr(termios, f"B{modes[opcode]}", None)
                if speed is not None:
                    attrs[index] = speed
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except (OSError, termios.error, ValueError):
        # An unsupported individual terminal mode must not reject the PTY.
        pass


def _prepare_shell_attach_input(fd: int) -> None:
    """Make only the client-facing PTY input transparent, before the first write."""
    attrs = termios.tcgetattr(fd)
    attrs[0] = 0  # No CR translation, stripping, or software flow control.
    attrs[3] &= ~(termios.ICANON | termios.ISIG | termios.IEXTEN | termios.ECHO | termios.ECHONL)
    attrs[6][termios.VMIN] = 1
    attrs[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, attrs)


def _set_terminal_size(fd: int, size: tuple[int, int, int, int]) -> None:
    width, height, pixwidth, pixheight = size
    try:
        fcntl.ioctl(
            fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", height, width, pixheight, pixwidth),
        )
    except OSError:
        pass


class GatewaySSHSession(asyncssh.SSHServerSession):
    """Route frontend session operations to the owning dispatcher or target channel."""

    def __init__(self, gateway: GatewaySSHServer):
        self.gateway = gateway
        self.channel: Any = None
        self.kind: str | None = None
        self.command: str | None = None
        self._exec: ExecChannel | None = None
        self.term_type: str | None = None
        self.term_size = (80, 24, 0, 0)
        self.term_modes: dict[int, int] = {}
        self._pty = False
        self._process: asyncio.subprocess.Process | None = None
        self._pty_master: int | None = None
        self._pty_reader_transport: Any = None
        self._pty_writer_transport: Any = None
        self._input: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._queued_bytes = 0
        self._read_paused = False
        self._writable = asyncio.Event()
        self._writable.set()
        self._closed = False
        self._eof = False
        self._task: asyncio.Task | None = None
        self._termination_lock = asyncio.Lock()
        self._tty_name = ""
        self._pty_veof = b"\x04"

    def connection_made(self, channel: Any) -> None:
        self.channel = channel

    def pty_requested(
        self,
        term_type: str,
        term_size: tuple[int, int, int, int],
        term_modes: dict[int, int],
    ) -> bool:
        if self.gateway.connection is not None and _key_is_restricted(self.gateway.connection):
            return False
        self._pty = True
        self.term_type = term_type
        self.term_size = term_size
        self.term_modes = dict(term_modes)
        return True

    def shell_requested(self) -> bool:
        self.kind = "shell"
        return self._pty

    def exec_requested(self, command: str) -> bool:
        if "\x00" in command:
            return False
        self.kind = "exec"
        self.command = command
        return True

    def subsystem_requested(self, subsystem: str) -> bool:
        if subsystem != "sftp" or self._pty:
            return False
        self.kind = "sftp"
        return True

    def session_started(self) -> None:
        # The refresh verb and the OpenSSH subsystem marker are fixed dispatcher
        # commands. Preserve the legacy empty-command OpenSSH behavior as well.
        # OpenSSH -X generates untrusted X11 authorization. AsyncSSH's X11
        # forwarding alone cannot enforce that policy for an allocated display.
        if (self.kind == "exec" and self.command not in ("", AGENT_REFRESH_COMMAND, SFTP_COMMAND)
                and not self.channel.get_x11_display()):
            self._exec = ExecChannel(self.channel)
            self._task = asyncio.create_task(self._run_exec(self._exec, self.term_size))
        else:
            self._task = asyncio.create_task(self._run())

    async def _run_exec(
        self, relay: ExecChannel, initial_size: tuple[int, int, int, int],
    ) -> None:
        try:
            current = await self.gateway.channel_policy()
            restricted = (self.gateway.connection is not None and
                          _key_is_restricted(self.gateway.connection))
            if restricted and uses_agent(current, self.gateway.session_name):
                raise GatewayError("forwarded agent use is disabled by frontend key restrictions")
            # Key validation can probe a forwarded agent via ssh-add. Keep that
            # work off the event loop serving other frontend channels.
            options = await asyncio.to_thread(
                build_target_connection_options, current, self.gateway.session_name,
                frontend_agent_socket=None if restricted else self.channel.get_agent_path(),
            )
            env = {k: v for k, v in self.channel.get_environment().items()
                   if k == "LANG" or k.startswith("LC_")}
            async with AsyncExitStack() as stack:
                if options["agent_path"]:
                    # AsyncSSH interprets client_keys=[] as loading default disk keys.
                    # Supply only live agent keypairs for this authentication attempt.
                    agent = await stack.enter_async_context(
                        asyncssh.connect_agent(options["agent_path"])
                    )
                    identities = options["agent_identities"]
                    allowed = [asyncssh.read_public_key(p).public_data for p in identities or ()]
                    keys = await agent.get_keys(allowed)
                    if not keys:
                        raise GatewayError("forwarded agent has no matching identities")
                    options.update(client_keys=keys, agent_path=None)
                connection = await stack.enter_async_context(asyncssh.connect(**options))
                if relay.closed:
                    return
                chan, _ = await connection.create_session(
                    lambda: relay, self.command, encoding=None, env=env,
                    request_pty="force" if self._pty else False, term_type=self.term_type,
                    term_size=initial_size, term_modes=self.term_modes,
                )
                await chan.wait_closed()
        except (GatewayError, OSError, ValueError, asyncssh.Error) as exc:
            if not self._closed:
                self.channel.write_stderr(f"SSH Hub target exec failed: {exc}\n".encode())
                self.channel.exit(255)

    def data_received(self, data: bytes, datatype: int | None) -> None:
        if self._closed or self._eof:
            return
        if self._exec is not None:
            self._exec.write(data)
            return
        self._input.put_nowait(data)
        self._queued_bytes += len(data)
        if self._queued_bytes > 1024 * 1024 and not self._read_paused:
            self.channel.pause_reading()
            self._read_paused = True

    def eof_received(self) -> bool:
        if not self._eof:
            self._eof = True
            if self._exec is not None:
                self._exec.write_eof()
            else:
                self._input.put_nowait(None)
        # Keep the channel half-open so output and the final exit status can
        # still flow after client stdin EOF.
        return True

    def terminal_size_changed(
        self, width: int, height: int, pixwidth: int, pixheight: int
    ) -> None:
        self.term_size = (width, height, pixwidth, pixheight)
        if self._exec is not None and self._pty:
            self._exec.resize(self.term_size)
        elif self._pty_master is not None:
            # TIOCSWINSZ already notifies the foreground group of this PTY.
            _set_terminal_size(self._pty_master, self.term_size)

    def signal_received(self, signal_name: str) -> None:
        if self._exec is not None:
            self._exec.signal(signal_name)

    def break_received(self, msec: int) -> bool:
        return self._pty and self._exec is not None and self._exec.send_break(msec)

    def pause_writing(self) -> None:
        self._writable.clear()
        if self._exec is not None:
            self._exec.set_output_paused(True)

    def resume_writing(self) -> None:
        self._writable.set()
        if self._exec is not None:
            self._exec.set_output_paused(False)

    def connection_lost(self, exc: Exception | None) -> None:
        self._closed = True
        if self._exec is not None:
            self._exec.closed = True
        self._writable.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
        self._input.put_nowait(None)
        if self._process is not None and self._process.returncode is None:
            asyncio.create_task(self._terminate_process())

    def _child_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        # Never inherit operator/client-controlled values for the internal
        # Session routing contract.
        for key in (
            "SSH_HUB_CREATE_FD",
            "SSH_HUB_ALLOWED_USER",
            "SSH_HUB_SESSION_MODE",
            "SSH_HUB_RUNTIME_SESSION",
            "SSH_HUB_SESSION_ID",
        ):
            env.pop(key, None)
        for key, value in self.channel.get_environment().items():
            if key == "LANG" or key.startswith("LC_"):
                env[key] = value

        if self._pty:
            env["SSH_TTY"] = self._tty_name
            env["TERM"] = self.term_type or "xterm"
        else:
            env.pop("SSH_TTY", None)
            env.pop("TERM", None)

        if self.kind == "exec":
            # Empty command is meaningful and must remain distinguishable from shell.
            env["SSH_ORIGINAL_COMMAND"] = self.command if self.command is not None else ""
        elif self.kind == "sftp":
            env["SSH_ORIGINAL_COMMAND"] = SFTP_COMMAND
        else:
            env.pop("SSH_ORIGINAL_COMMAND", None)

        # Only persistent Shell requests consume Session identity. SFTP and
        # Exec continue to use the configured target without a runtime PTY.
        if self.kind == "shell" and self.gateway.session_identity is not None:
            identity = self.gateway.session_identity
            env["SSH_HUB_ALLOWED_USER"] = self.gateway.allowed_user
            env["SSH_HUB_SESSION_MODE"] = identity.mode
            env["SSH_HUB_RUNTIME_SESSION"] = identity.runtime_name
            if identity.session_id is not None:
                env["SSH_HUB_SESSION_ID"] = identity.session_id

        restricted = (
            self.gateway.connection is not None
            and _key_is_restricted(self.gateway.connection)
        )
        agent_path = None if restricted else self.channel.get_agent_path()
        if restricted:
            env["SSH_HUB_AGENT_DISABLED"] = "1"
        else:
            env.pop("SSH_HUB_AGENT_DISABLED", None)
        if agent_path:
            env["SSH_AUTH_SOCK"] = agent_path
        else:
            env.pop("SSH_AUTH_SOCK", None)

        display = None if restricted else self.channel.get_x11_display()
        if display:
            env["DISPLAY"] = display
            env["XAUTHORITY"] = str(self.gateway.xauth_path)
            env["SSH_HUB_X11_FORWARDING"] = "1"
        else:
            env.pop("DISPLAY", None)
            env.pop("XAUTHORITY", None)
            env.pop("SSH_HUB_X11_FORWARDING", None)

        peer = self.channel.get_extra_info("peername")
        local = self.channel.get_extra_info("sockname")
        if isinstance(peer, tuple) and isinstance(local, tuple):
            env["SSH_CONNECTION"] = f"{peer[0]} {peer[1]} {local[0]} {local[1]}"
            env["SSH_CLIENT"] = f"{peer[0]} {peer[1]} {local[1]}"
        return env

    async def _pty_streams(self, master: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        loop = asyncio.get_running_loop()
        read_pipe = os.fdopen(os.dup(master), "rb", buffering=0)
        reader = asyncio.StreamReader()
        reader_protocol = asyncio.StreamReaderProtocol(reader)
        read_transport, _ = await loop.connect_read_pipe(
            lambda: reader_protocol, read_pipe
        )

        write_pipe = os.fdopen(os.dup(master), "wb", buffering=0)
        write_protocol_factory = lambda: asyncio.streams.FlowControlMixin(loop=loop)
        write_transport, write_protocol = await loop.connect_write_pipe(
            write_protocol_factory, write_pipe
        )
        writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
        self._pty_reader_transport = read_transport
        self._pty_writer_transport = write_transport
        return reader, writer

    async def _pump_input(self, writer: Any, *, is_pty: bool) -> None:
        try:
            while True:
                data = await self._input.get()
                if data is None:
                    if self.kind == "shell":
                        # Disconnect/EOF detaches the dtach/tmux client. It must
                        # not inject Ctrl-D into the persistent remote shell.
                        await self._terminate_process()
                    elif is_pty:
                        # For one-shot PTY Exec, preserve normal terminal EOF.
                        writer.write(self._pty_veof)
                        await writer.drain()
                    else:
                        writer.close()
                        try:
                            await writer.wait_closed()
                        except (OSError, RuntimeError):
                            pass
                    return

                writer.write(data)
                await writer.drain()
                self._queued_bytes = max(0, self._queued_bytes - len(data))
                if self._read_paused and self._queued_bytes < 256 * 1024:
                    self.channel.resume_reading()
                    self._read_paused = False
        except (BrokenPipeError, ConnectionResetError, OSError, asyncssh.Error):
            return

    async def _pump_output(self, reader: Any, *, stderr: bool = False) -> None:
        while True:
            try:
                data = await reader.read(65536)
            except OSError:
                # PTY master returns EIO when its slave side exits.
                return
            if not data:
                return
            await self._writable.wait()
            if self._closed:
                return
            if stderr:
                self.channel.write_stderr(data)
            else:
                self.channel.write(data)

    async def _run(self) -> None:
        if self.kind is None:
            self.channel.write_stderr(b"unsupported SSH session request\n")
            self.channel.exit(127)
            return
        if self.kind == "shell" and not self._pty:
            self.channel.write_stderr(b"an SSH PTY is required for a persistent shell\n")
            self.channel.exit(1)
            return

        argv = [
            sys.executable,
            "-m",
            "ssh_hub_manager",
            "--config",
            str(self.gateway.config.source_path),
            "gateway-dispatch",
            self.gateway.session_name,
        ]
        input_task: asyncio.Task | None = None
        output_tasks: list[asyncio.Task] = []
        slave = -1

        try:
            identity = self.gateway.session_identity
            recover = (self.kind == "shell" and identity is not None and
                       identity.mode in {"resume", "shared"} and
                       self.gateway.config.session_backend.kind == "dtach")
            await self.gateway.channel_policy(recover=recover)
            if self._pty:
                master, slave = pty.openpty()
                self._pty_master = master
                self._tty_name = os.ttyname(slave)
                _apply_terminal_modes(slave, self.term_modes)
                if self.kind == "shell":
                    _prepare_shell_attach_input(slave)
                try:
                    cc = termios.tcgetattr(slave)[6]
                    self._pty_veof = cc[termios.VEOF]
                    if isinstance(self._pty_veof, int):
                        self._pty_veof = bytes([self._pty_veof & 0xFF])
                except (OSError, termios.error, ValueError, IndexError):
                    self._pty_veof = b"\x04"
                _set_terminal_size(master, self.term_size)
                # Build the child environment after the PTY slave name is known.
                env = self._child_environment()
                pass_fds = self.gateway.shell_create_fds(env)

                def acquire_controlling_tty() -> None:
                    fcntl.ioctl(0, termios.TIOCSCTTY, 0)

                self._process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env=env,
                    start_new_session=True,
                    preexec_fn=acquire_controlling_tty,
                    pass_fds=pass_fds,
                )
                os.close(slave)
                slave = -1
                reader, writer = await self._pty_streams(master)
                input_task = asyncio.create_task(
                    self._pump_input(writer, is_pty=True)
                )
                output_tasks.append(asyncio.create_task(self._pump_output(reader)))
            else:
                self._tty_name = ""
                env = self._child_environment()
                self._process = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                )
                input_task = asyncio.create_task(
                    self._pump_input(self._process.stdin, is_pty=False)
                )
                output_tasks.extend([
                    asyncio.create_task(self._pump_output(self._process.stdout)),
                    asyncio.create_task(self._pump_output(self._process.stderr, stderr=True)),
                ])

            returncode = await self._process.wait()
            await asyncio.gather(*output_tasks, return_exceptions=True)
            if input_task is not None and not input_task.done():
                input_task.cancel()
            if input_task is not None:
                await asyncio.gather(input_task, return_exceptions=True)

            if not self._closed:
                if returncode < 0:
                    signame = signal.Signals(-returncode).name.removeprefix("SIG")
                    self.channel.exit_with_signal(signame)
                else:
                    self.channel.exit(returncode)
        except asyncio.CancelledError:
            await self._terminate_process()
            raise
        except (GatewayError, OSError, termios.error, subprocess.SubprocessError, asyncssh.Error) as exc:
            if not self._closed:
                self.channel.write_stderr(
                    f"SSH Hub channel dispatch failed: {exc}\n".encode(
                        "utf-8", errors="replace"
                    )
                )
                self.channel.exit(255)
        finally:
            if slave >= 0:
                try:
                    os.close(slave)
                except OSError:
                    pass
            if input_task is not None and not input_task.done():
                input_task.cancel()
            for task in output_tasks:
                if not task.done():
                    task.cancel()
            pending = ([input_task] if input_task is not None else []) + output_tasks
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for transport in (self._pty_reader_transport, self._pty_writer_transport):
                if transport is not None:
                    transport.close()
            if self._pty_master is not None:
                try:
                    os.close(self._pty_master)
                except OSError:
                    pass
                self._pty_master = None

    async def _terminate_process(self) -> None:
        async with self._termination_lock:
            process = self._process
            if process is None or process.returncode is not None:
                return
            try:
                os.killpg(process.pid, signal.SIGHUP)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2)
            except asyncio.TimeoutError:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass


@asynccontextmanager
async def listener_group(config: HubConfig, name: str, host_key: Path):
    """Run one target-specific gateway on every configured local address."""
    check_gateway(config, name, host_key)
    session = resolve_session(config, name, allow_disabled=config.session_backend.kind == "dtach")
    _secure_directory(config.hub.state_dir, "Hub state directory")
    xauth_dir = config.hub.state_dir / "xauth"
    _secure_directory(xauth_dir, "Xauthority directory")
    xauth_path = xauth_dir / f"{name}.Xauthority"
    allowed_user = pwd.getpwuid(os.geteuid()).pw_name
    listen_hosts = config.hub.listen_hosts or (config.hub.listen_host,)
    listeners = []

    try:
        # Each explicit address gets its own socket, while all sockets share
        # the same configured Session, authentication policy and server factory.
        # If any bind fails, close earlier sockets rather than run partially.
        for listen_host in listen_hosts:
            listener = await asyncssh.listen(
                listen_host,
                session.listen_port,
                server_factory=lambda: GatewaySSHServer(
                    config, name, allowed_user, xauth_path
                ),
                server_host_keys=[str(host_key)],
                authorized_client_keys=str(config.client_auth.authorized_keys_file),
                public_key_auth=True,
                password_auth=False,
                kbdint_auth=False,
                gss_auth=False,
                gss_kex=False,
                host_based_auth=False,
                allow_pty=True,
                agent_forwarding=uses_agent(config, name),
                x11_forwarding=True,
                x11_auth_path=str(xauth_path),
                accept_env=["LANG", "LC_*"],
                encoding=None,
                line_editor=False,
                login_timeout=60,
                rdns_lookup=False,
            )
            listeners.append(listener)

        yield listeners
    finally:
        for listener in listeners:
            listener.close()
        if listeners:
            await asyncio.gather(
                *(listener.wait_closed() for listener in listeners),
                return_exceptions=True,
            )


async def serve_gateway(config: HubConfig, name: str, host_key: Path) -> None:
    # Retained for tmux and rollback of an existing per-template installation.
    async with listener_group(config, name, host_key) as listeners:
        await asyncio.gather(*(listener.wait_closed() for listener in listeners))
