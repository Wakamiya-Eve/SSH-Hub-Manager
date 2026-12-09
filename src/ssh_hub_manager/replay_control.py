"""Private Unix-socket protocol for reading a bounded terminal replay buffer."""

from __future__ import annotations

import os
import socket
import stat
import struct
from pathlib import Path

from .replay_buffer import (
    BoundedReplayBuffer,
    REPLAY_PROTOCOL_MAGIC,
    REPLAY_REQUEST_PING,
    REPLAY_REQUEST_SNAPSHOT,
)


def prepare_replay_control_socket(path: Path) -> socket.socket:
    """Create a private control listener, removing only a safe stale socket."""
    if path.exists() or path.is_symlink():
        info = path.lstat()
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
        os.chmod(path, 0o600)
        server.listen(8)
        server.setblocking(False)
        return server
    except OSError:
        server.close()
        path.unlink(missing_ok=True)
        raise


def serve_replay_control(
    server: socket.socket,
    buffer: BoundedReplayBuffer,
) -> None:
    """Serve one PING or SNAP request without blocking PTY capture indefinitely."""
    connection, _ = server.accept()
    with connection:
        connection.settimeout(1.0)
        request = _recv_exact(connection, 4)
        if request == REPLAY_REQUEST_PING:
            payload = struct.pack("!I", buffer.max_bytes)
        elif request == REPLAY_REQUEST_SNAPSHOT:
            payload = buffer.snapshot()
        else:
            payload = b""
        connection.sendall(struct.pack("!4sI", REPLAY_PROTOCOL_MAGIC, len(payload)))
        if payload:
            connection.sendall(payload)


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


__all__ = ["prepare_replay_control_socket", "serve_replay_control"]
