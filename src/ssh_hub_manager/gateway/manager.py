"""One dtach Gateway. Each template owns a group of listening sockets."""

import asyncio
import hashlib
import json
import os
import re
import socket
import struct
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path

import asyncssh

from ..backends import BackendError, create_backend
from ..config_store import StaleRevision, config_lock, read
from ..models import HubConfig
from .channel_gateway import listener_group
from .session_identity import describe_runtime_name, validate_runtime_namespaces
from .shell import GatewayError


def _address(config: HubConfig) -> bytes:
    # Linux abstract socket: no stale inode after crashes or systemd restarts.
    digest = hashlib.sha256(os.fsencode(config.source_path.resolve())).hexdigest()
    return f"\0ssh-hub-{os.geteuid()}-{digest}".encode()


def _check_peer(sock) -> None:
    _, uid, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != os.geteuid():
        raise PermissionError("unexpected Gateway peer")


def _exchange(sock, command: str) -> dict:
    _check_peer(sock)
    sock.sendall(command.encode() + b"\n")
    with sock.makefile("rb") as stream:
        line = stream.readline(1024 * 1024)
    if not line.endswith(b"\n"):
        raise OSError("incomplete Gateway response")
    data = json.loads(line)
    if data == {"error": "stale"}:
        raise StaleRevision
    if not isinstance(data, dict) or "listeners" not in data:
        raise OSError("Gateway request failed")
    return data


def query(config: HubConfig, *, apply: str | None = None) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(_address(config))
        return _exchange(sock, "status" if apply is None else f"apply {apply}")


def unified_running(config: HubConfig) -> bool:
    # Called under the exclusive edit lock. Check the socket owner without
    # waiting on an application reply (apply may be waiting for that lock).
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(1)
            sock.connect(_address(config))
            _check_peer(sock)
            return True
    except (ConnectionRefusedError, PermissionError, FileNotFoundError):
        return False


@asynccontextmanager
async def _read_lease(path):
    # A concurrent writer can be checking runtimes or legacy units. Never
    # block the event loop serving live SSH channels while awaiting its lock.
    while True:
        lease = config_lock(path, nonblocking=True)
        try:
            lease.__enter__()
            break
        except BlockingIOError:
            await asyncio.sleep(0.05)
    try:
        yield
    finally:
        lease.__exit__(None, None, None)


class Manager:
    def __init__(self, config: HubConfig, host_key: Path, backend):
        self.initial = config
        self.lock = asyncio.Lock()
        self.path = config.source_path
        self.host_key = host_key
        self.backend = backend
        self.groups = {}
        self.rows = []
        self.revision = None

    def _live(self, config):
        return {describe_runtime_name(config, item.name)[0] for item in self.backend.list_sessions()}

    async def start(self):
        await self.apply()

    async def apply(self, expected=None):
        async with self.lock:
            # No Dashboard IPC is performed under the writer lock. Keep this
            # shared lease through the bind so a stale enable cannot win a race.
            async with _read_lease(self.path):
                snapshot = read(self.path)
                if expected is not None and expected != snapshot.revision:
                    raise StaleRevision
                config = snapshot.config
                if (config.session_backend.kind != "dtach" or
                        config.session_backend != self.initial.session_backend or
                        config.hub != self.initial.hub or config.client_auth != self.initial.client_auth or
                        config.credential_providers != self.initial.credential_providers):
                    raise GatewayError("deployment changed; restart required")
                validate_runtime_namespaces(config)
                live = await asyncio.to_thread(self._live, config)
                await self._reconcile(config, live)
                self.revision = snapshot.revision
                return self.report()

    async def _reconcile(self, config, live):
        wanted = {}
        rows = {}
        for name, session in config.sessions.items():
            enabled = session.enabled and config.targets[session.target].enabled
            rows[name] = dict(name=name, port=session.listen_port, addresses=[], state="stopped")
            if session.listen_port is not None and (enabled or name in live):
                wanted[name] = "listening" if enabled else "recovery"

        # Closing the acceptors leaves established SSH transports and dtach
        # masters intact. Never reuse an acceptor for a different destination.
        for name, (previous, stack) in list(self.groups.items()):
            old = previous.sessions[name]
            target = previous.targets[old.target]
            current = config.sessions.get(name)
            if (name not in wanted or old.listen_port != current.listen_port or
                    old.target != current.target or
                    target.destination != config.targets[current.target].destination or
                    target.port != config.targets[current.target].port or
                    target.credential_provider != config.targets[current.target].credential_provider):
                await stack.aclose()
                del self.groups[name]

        for name, state in wanted.items():
            row = rows[name]
            if name not in self.groups:
                stack = AsyncExitStack()
                try:
                    await stack.enter_async_context(listener_group(config, name, self.host_key))
                except (OSError, ValueError, asyncssh.Error) as exc:
                    row.update(state="failed", error="bind_failed" if isinstance(exc, OSError) else "check_failed")
                    continue
                self.groups[name] = (config, stack)
            row.update(state=state, addresses=list(config.hub.listen_hosts or (config.hub.listen_host,)))
        self.rows = list(rows.values())

    def report(self):
        return dict(pid=os.getpid(), revision=self.revision, listeners=self.rows)

    async def maintain(self):
        # Finish draining even if a shell exits outside the Dashboard. Retry
        # missing interfaces after boot without applying unrequested edits.
        while True:
            await asyncio.sleep(10)
            if any(row["state"] in {"failed", "recovery"} for row in self.rows):
                try:
                    await self.apply(self.revision)
                except (OSError, ValueError, BackendError, StaleRevision):
                    continue

    async def close(self):
        async with self.lock:
            await asyncio.gather(*(stack.aclose() for _, stack in self.groups.values()))
            self.groups.clear()
            self.revision = None

    async def handle(self, reader, writer):
        try:
            _check_peer(writer.get_extra_info("socket"))
            command = await asyncio.wait_for(reader.readline(), 2)
            if command == b"status\n":
                async with self.lock:
                    report = self.report()
            elif re.fullmatch(rb"apply [0-9a-f]{64}\n", command):
                try:
                    report = await self.apply(command[6:-1].decode())
                except StaleRevision:
                    report = {"error": "stale"}
            else:
                return
            writer.write(json.dumps(report).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
        except (OSError, ValueError, BackendError):
            pass
        finally:
            writer.close()


async def serve_all(config: HubConfig, host_key: Path):
    backend = create_backend(config.session_backend, config.hub.state_dir,
                             require_running=config.hub.require_backend_service)
    manager = Manager(config, host_key, backend)
    # Reserve the singleton address before the first TCP bind.
    async with await asyncio.start_unix_server(manager.handle, _address(config),
                                              limit=256, start_serving=False) as server:
        try:
            await manager.start()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(manager.maintain())
                await server.serve_forever()
        finally:
            await manager.close()
