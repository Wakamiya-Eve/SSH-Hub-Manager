"""Private control and ordered live fan-out for bounded terminal replay."""

from __future__ import annotations

import socket
import stat
import struct
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .replay_buffer import (
    BoundedReplayBuffer,
    MAX_REPLAY_BUFFER_BYTES,
    REPLAY_PROTOCOL_MAGIC,
    REPLAY_REQUEST_LIVE,
    REPLAY_REQUEST_PING,
    REPLAY_REQUEST_SNAPSHOT,
)

MAX_REPLAY_STREAM_PENDING_BYTES = 2 * MAX_REPLAY_BUFFER_BYTES + 64 * 1024


def prepare_replay_control_socket(path: Path) -> socket.socket:
    """Create a private control listener, removing only a safe stale socket."""
    if path.exists() or path.is_symlink():
        info = path.lstat()
        import os
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise OSError(f"unsafe replay control socket path: {path}")
        path.unlink()

    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        server.bind(str(path))
        import os
        os.chmod(path, 0o600)
        server.listen(32)
        server.setblocking(False)
        return server
    except OSError:
        server.close()
        path.unlink(missing_ok=True)
        raise


def _recv_exact(connection: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise OSError("incomplete replay control request")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@dataclass(slots=True)
class _LiveClient:
    pending: deque[memoryview]
    pending_bytes: int


class ReplayControlHub:
    """Atomically snapshot and subscribe clients to the observer's live stream.

    The observer reader and this hub run on the same event-loop thread. A LIVE
    request is therefore ordered against every PTY chunk: a chunk is either
    already in the snapshot or queued after it, never in both or neither.
    """

    def __init__(
        self,
        server: socket.socket,
        buffer: BoundedReplayBuffer,
        *,
        max_pending_bytes: int | None = None,
    ):
        if max_pending_bytes is None:
            max_pending_bytes = 2 * buffer.max_bytes + 64 * 1024
        if max_pending_bytes < buffer.max_bytes + 8:
            raise ValueError("live replay pending limit must hold one full snapshot")
        self.server = server
        self.buffer = buffer
        self.max_pending_bytes = max_pending_bytes
        self._clients: dict[socket.socket, _LiveClient] = {}

    def readable_clients(self) -> tuple[socket.socket, ...]:
        return tuple(self._clients)

    def writable_clients(self) -> tuple[socket.socket, ...]:
        return tuple(
            connection
            for connection, client in self._clients.items()
            if client.pending
        )

    def accept_one(self) -> None:
        try:
            connection, _ = self.server.accept()
        except BlockingIOError:
            return
        try:
            connection.settimeout(1.0)
            request = _recv_exact(connection, 4)
            if request == REPLAY_REQUEST_LIVE:
                snapshot = self.buffer.snapshot()
                initial = struct.pack(
                    "!4sI", REPLAY_PROTOCOL_MAGIC, len(snapshot)
                ) + snapshot
                if len(initial) > self.max_pending_bytes:
                    return
                connection.setblocking(False)
                self._clients[connection] = _LiveClient(
                    pending=deque([memoryview(initial)]),
                    pending_bytes=len(initial),
                )
                connection = None
                return

            if request == REPLAY_REQUEST_PING:
                payload = struct.pack("!I", self.buffer.max_bytes)
            elif request == REPLAY_REQUEST_SNAPSHOT:
                payload = self.buffer.snapshot()
            else:
                payload = b""
            connection.sendall(
                struct.pack("!4sI", REPLAY_PROTOCOL_MAGIC, len(payload))
            )
            if payload:
                connection.sendall(payload)
        finally:
            if connection is not None:
                connection.close()

    def publish(self, data: bytes) -> None:
        """Append once, then queue the same ordered chunk for each live client."""
        if not data:
            return
        chunk = bytes(data)
        self.buffer.append(chunk)
        for connection, client in tuple(self._clients.items()):
            if client.pending_bytes + len(chunk) > self.max_pending_bytes:
                self.drop_client(connection)
                continue
            client.pending.append(memoryview(chunk))
            client.pending_bytes += len(chunk)

    def flush(self, connection: socket.socket) -> None:
        """Make non-blocking progress on one client's queued output."""
        client = self._clients.get(connection)
        if client is None:
            return
        while client.pending:
            view = client.pending[0]
            try:
                written = connection.send(view)
            except BlockingIOError:
                return
            except OSError:
                self.drop_client(connection)
                return
            if written <= 0:
                self.drop_client(connection)
                return
            client.pending_bytes -= written
            if written == len(view):
                client.pending.popleft()
            else:
                client.pending[0] = view[written:]
                return

    def check_client(self, connection: socket.socket) -> None:
        """Drop clients which send unexpected data or have closed their side."""
        if connection not in self._clients:
            return
        try:
            data = connection.recv(1)
        except BlockingIOError:
            return
        except OSError:
            self.drop_client(connection)
            return
        if data:
            self.drop_client(connection)
        else:
            self.drop_client(connection)

    def drop_client(self, connection: socket.socket) -> None:
        self._clients.pop(connection, None)
        try:
            connection.close()
        except OSError:
            pass

    def close(self) -> None:
        for connection in tuple(self._clients):
            self.drop_client(connection)


def serve_replay_control(
    server: socket.socket,
    buffer: BoundedReplayBuffer,
) -> None:
    """Compatibility one-shot PING/SNAPSHOT handler used by focused tests."""
    hub = ReplayControlHub(server, buffer)
    hub.accept_one()
    hub.close()


__all__ = [
    "MAX_REPLAY_STREAM_PENDING_BYTES",
    "ReplayControlHub",
    "prepare_replay_control_socket",
    "serve_replay_control",
]
