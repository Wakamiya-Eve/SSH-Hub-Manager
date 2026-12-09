"""dtach RAW replay buffer control and per-client replay adapter."""

from __future__ import annotations

import os
import socket
import struct
import sys
import time
import uuid
from typing import Callable

from .backends.base import BackendError, TerminalRestoreMode, validate_session_name
from .backends.dtach_runtime import DtachSessionRuntime
from .dtach_output import DtachPTYOutputTap, replay_socket_path
from .replay_buffer import (
    DEFAULT_REPLAY_BUFFER_BYTES,
    REPLAY_PROTOCOL_MAGIC,
    REPLAY_REQUEST_PING,
    REPLAY_REQUEST_SNAPSHOT,
    BoundedReplayBuffer,
)


def _recv_exact(connection: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise BackendError("dtach replay worker closed its control connection")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


class DtachReplayBuffer:
    """Manage the per-session observer and request bounded in-memory snapshots.

    The worker shares DtachPTYOutputTap's single observer connection. If a
    transcript recorder already owns that tap, the same worker also maintains
    this buffer; no second observer or PTY is created.
    """

    def __init__(
        self,
        runtime: DtachSessionRuntime,
        output_tap: DtachPTYOutputTap | None = None,
        *,
        max_bytes: int | None = None,
        ready_timeout: float = 8.0,
        poll_interval: float = 0.05,
    ):
        self.runtime = runtime
        self.output_tap = output_tap or DtachPTYOutputTap(runtime)
        if max_bytes is None:
            max_bytes = self.output_tap.replay_buffer_bytes
        BoundedReplayBuffer(max_bytes)
        if ready_timeout <= 0 or poll_interval <= 0:
            raise ValueError("replay readiness timings must be positive")
        self.max_bytes = max_bytes
        self.ready_timeout = ready_timeout
        self.poll_interval = poll_interval

    def start(self, name: str) -> str:
        """Start a buffer-only observer unless the shared tap is already active."""
        validate_session_name(name)
        if self.runtime.health(name) is None:
            raise BackendError(f"dtach session is not running: {name}")

        active = self.output_tap.active_id(name)
        if active is None:
            active = f"replay-{uuid.uuid4().hex}"
            self.output_tap.attach_replay(name, active, max_bytes=self.max_bytes)

        try:
            self._wait_ready(name)
        except Exception:
            current = self.output_tap.active_id(name)
            if current is not None and current.startswith("replay-"):
                try:
                    self.output_tap.detach(name, current)
                except BackendError:
                    pass
            raise
        return active

    def _request(self, name: str, request: bytes) -> bytes:
        path = replay_socket_path(self.runtime, name)
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(2.0)
            connection.connect(str(path))
            connection.sendall(request)
            header = _recv_exact(connection, 8)
            magic, size = struct.unpack("!4sI", header)
            if magic != REPLAY_PROTOCOL_MAGIC:
                raise BackendError("unsupported dtach replay control protocol")
            if size > self.max_bytes:
                raise BackendError("dtach replay worker returned an oversized snapshot")
            return _recv_exact(connection, size) if size else b""
        except OSError as exc:
            raise BackendError(f"cannot query dtach replay buffer: {exc}") from exc
        finally:
            connection.close()

    def _wait_ready(self, name: str) -> None:
        deadline = time.monotonic() + self.ready_timeout
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            if self.output_tap.active_id(name) is not None:
                try:
                    capacity = self._request(name, REPLAY_REQUEST_PING)
                    if len(capacity) != 4:
                        raise BackendError("invalid dtach replay readiness response")
                    actual = struct.unpack("!I", capacity)[0]
                    if actual != self.max_bytes:
                        raise BackendError(
                            f"dtach replay buffer capacity mismatch: expected "
                            f"{self.max_bytes}, worker has {actual}"
                        )
                    return
                except (OSError, BackendError) as exc:
                    last_error = exc
            time.sleep(self.poll_interval)
        detail = f": {last_error}" if last_error else ""
        raise BackendError(f"dtach replay worker readiness timeout{detail}")

    def snapshot(self, name: str) -> bytes:
        """Read only the bounded live-session buffer, never transcript files."""
        validate_session_name(name)
        if self.output_tap.active_id(name) is None:
            raise BackendError(f"dtach replay buffer is not running: {name}")
        return self._request(name, REPLAY_REQUEST_SNAPSHOT)

    def stop(self, name: str) -> None:
        """Stop a buffer-only worker; do not accidentally stop a transcript tap."""
        validate_session_name(name)
        active = self.output_tap.active_id(name)
        if active is None:
            return
        if not active.startswith("replay-"):
            raise BackendError(
                "the active dtach observer also owns transcript recording; "
                "stop it through the transcript lifecycle"
            )
        self.output_tap.detach(name, active)


class DtachRawReplayRestorer:
    """Replay a bounded snapshot to the attaching client's terminal, then attach."""

    mode = TerminalRestoreMode.RAW_REPLAY

    def __init__(
        self,
        replay_buffer: DtachReplayBuffer,
        *,
        write: Callable[[bytes], None] | None = None,
    ):
        self.replay_buffer = replay_buffer
        self._write = write or self._write_terminal

    @staticmethod
    def _write_terminal(data: bytes) -> None:
        view = memoryview(data)
        fd = sys.stdout.fileno()
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("terminal replay write made no progress")
            view = view[written:]

    def attach(self, name: str, live_attach: Callable[[], int]) -> int:
        """Write replay only to this client's stdout, then invoke live attach once."""
        snapshot = self.replay_buffer.snapshot(name)
        if snapshot:
            self._write(snapshot)
        return live_attach()


__all__ = ["DtachReplayBuffer", "DtachRawReplayRestorer"]
