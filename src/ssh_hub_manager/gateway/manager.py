"""One dtach Gateway. Each template owns a group of listening sockets."""

import asyncio
import hashlib
import json
import os
import socket
import struct
from contextlib import AsyncExitStack
from pathlib import Path

import asyncssh

from ..backends import create_backend
from ..config_store import read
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
    if not isinstance(data, dict) or "listeners" not in data:
        raise OSError("Gateway request failed")
    return data


def query(config: HubConfig) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(_address(config))
        return _exchange(sock, "status")


class Manager:
    def __init__(self, config: HubConfig, host_key: Path, backend):
        self.path = config.source_path
        self.host_key = host_key
        self.backend = backend
        self.groups = {}
        self.rows = []
        self.revision = None

    def _live(self, config):
        return {describe_runtime_name(config, item.name)[0] for item in self.backend.list_sessions()}

    async def start(self):
        snapshot = read(self.path)
        config = snapshot.config
        if config.session_backend.kind != "dtach":
            raise GatewayError("unified Gateway requires dtach")
        validate_runtime_namespaces(config)
        live = await asyncio.to_thread(self._live, config)
        for name, session in config.sessions.items():
            enabled = session.enabled and config.targets[session.target].enabled
            row = dict(name=name, port=session.listen_port, addresses=[], state="stopped")
            self.rows.append(row)
            if session.listen_port is None or not (enabled or name in live):
                continue
            stack = AsyncExitStack()
            try:
                await stack.enter_async_context(listener_group(config, name, self.host_key))
            except (OSError, ValueError, asyncssh.Error) as exc:
                row.update(state="failed", error="bind_failed" if isinstance(exc, OSError) else "check_failed")
                continue
            self.groups[name] = stack
            row.update(state="listening" if enabled else "recovery",
                       addresses=list(config.hub.listen_hosts or (config.hub.listen_host,)))
        self.revision = snapshot.revision

    async def close(self):
        await asyncio.gather(*(stack.aclose() for stack in self.groups.values()))
        self.groups.clear()

    async def handle(self, reader, writer):
        try:
            _check_peer(writer.get_extra_info("socket"))
            command = await asyncio.wait_for(reader.readline(), 2)
            if command != b"status\n" or not self.revision:
                return
            report = dict(pid=os.getpid(), revision=self.revision, listeners=self.rows)
            writer.write(json.dumps(report).encode() + b"\n")
            await asyncio.wait_for(writer.drain(), 2)
        except (OSError, ValueError, TimeoutError):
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
            await server.serve_forever()
        finally:
            await manager.close()
