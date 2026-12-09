"""dtach RAW replay buffer control and ordered per-client live handoff."""

from __future__ import annotations

import argparse
import os
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Sequence

from .backends.base import BackendError, TerminalRestoreMode, validate_session_name
from .backends.dtach_runtime import DtachSessionRuntime
from .dtach_output import DtachPTYOutputTap, replay_socket_path
from .replay_buffer import (
    DEFAULT_REPLAY_BUFFER_BYTES,
    REPLAY_PROTOCOL_MAGIC,
    REPLAY_REQUEST_LIVE,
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
    transcript recorder already owns that tap, the same process maintains the
    buffer and serves ordered per-client live streams.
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
        """Start one observer per Runtime, safely across concurrent SSH channels."""
        validate_session_name(name)
        with self.output_tap.startup_lock(name):
            if self.runtime.health(name) is None:
                raise BackendError(f"dtach session is not running: {name}")

            started_id = None
            active = self.output_tap.active_id(name)
            if active is None:
                started_id = f"replay-{uuid.uuid4().hex}"
                self.output_tap.attach_replay(
                    name, started_id, max_bytes=self.max_bytes
                )

            try:
                self._wait_ready(name)
            except Exception:
                current = self.output_tap.active_id(name)
                if started_id is not None and current == started_id:
                    try:
                        self.output_tap.detach(name, started_id)
                    except BackendError:
                        pass
                raise

            # Return the identity actually holding the worker lock. This also
            # avoids returning a speculative ID when another observer won a
            # startup race.
            active = self.output_tap.active_id(name)
            if active is None:
                raise BackendError(
                    f"dtach replay observer stopped during startup: {name}"
                )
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

    def open_live_stream(self, name: str) -> tuple[socket.socket, bytes]:
        """Atomically register a live subscriber and return its initial snapshot.

        The control server captures the snapshot and registers the socket in one
        event-loop turn. Every later observer chunk is queued behind that
        snapshot, so the caller sees no gap, overlap or reordering.
        """
        validate_session_name(name)
        if self.output_tap.active_id(name) is None:
            raise BackendError(f"dtach replay buffer is not running: {name}")
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(2.0)
            connection.connect(str(replay_socket_path(self.runtime, name)))
            connection.sendall(REPLAY_REQUEST_LIVE)
            header = _recv_exact(connection, 8)
            magic, size = struct.unpack("!4sI", header)
            if magic != REPLAY_PROTOCOL_MAGIC:
                raise BackendError("unsupported dtach replay live-stream protocol")
            if size > self.max_bytes:
                raise BackendError("dtach replay worker returned an oversized snapshot")
            snapshot = _recv_exact(connection, size) if size else b""
            connection.setblocking(False)
            return connection, snapshot
        except (OSError, BackendError) as exc:
            connection.close()
            if isinstance(exc, BackendError):
                raise
            raise BackendError(f"cannot open dtach replay live stream: {exc}") from exc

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
    """Restore a client snapshot, then stream every later byte in exact order."""

    mode = TerminalRestoreMode.RAW_REPLAY

    def prepare(self, name: str) -> None:
        """Ensure the shared dtach observer and replay control socket are ready."""
        self.replay_buffer.start(name)

    def gate_launch(self, name: str, launch: Sequence[str]) -> list[str]:
        """Hold a new downstream SSH process until the observer is ready."""
        argv = list(launch)
        if not argv or any(not isinstance(item, str) or "\x00" in item for item in argv):
            raise BackendError("invalid dtach replay-gated launch argv")
        timeout = max(15.0, self.replay_buffer.ready_timeout + 5.0)
        return [
            sys.executable,
            "-m",
            "ssh_hub_manager.terminal_replay",
            "gate",
            "--socket",
            str(replay_socket_path(self.replay_buffer.runtime, name)),
            "--max-bytes",
            str(self.replay_buffer.max_bytes),
            "--timeout",
            str(timeout),
            "--",
            *argv,
        ]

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

    def attach(
        self,
        name: str,
        live_attach: Callable[[int | None], int],
    ) -> int:
        """Replay to this client's stdout while dtach carries only its input."""
        stream, snapshot = self.replay_buffer.open_live_stream(name)
        completed = threading.Event()
        result: list[int] = []
        errors: list[BaseException] = []

        def run_live_attach() -> None:
            try:
                # dtach still owns terminal input/raw-mode/resize handling. Its
                # output is suppressed because the observer stream is canonical.
                result.append(live_attach(subprocess.DEVNULL))
            except BaseException as exc:
                errors.append(exc)
            finally:
                completed.set()

        attach_thread = threading.Thread(
            target=run_live_attach,
            name=f"dtach-attach-{name}",
            daemon=True,
        )
        try:
            # Match dtach's own attach behavior, which clears the incoming
            # terminal before displaying the restored byte stream.
            self._write(b"\x1b[H\x1b[J")
            if snapshot:
                self._write(snapshot)
            attach_thread.start()
            drain_deadline = None

            while True:
                if completed.is_set():
                    if drain_deadline is None:
                        drain_deadline = time.monotonic() + 0.05
                    remaining = drain_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    readable, _, _ = select.select([stream], [], [], remaining)
                    if not readable:
                        break
                else:
                    readable, _, _ = select.select([stream], [], [], 0.2)
                    if not readable:
                        continue

                try:
                    chunk = stream.recv(65536)
                except BlockingIOError:
                    continue
                if not chunk:
                    if completed.wait(0.5):
                        break
                    raise BackendError(
                        "dtach replay live stream ended while the terminal was attached"
                    )
                self._write(chunk)

            attach_thread.join(timeout=1.0)
            if errors:
                raise errors[0]
            if not result:
                raise BackendError("dtach attach ended without an exit status")
            return result[0]
        finally:
            stream.close()
            # dtach normally restores cursor visibility on its stdout. Its
            # stdout is suppressed here, so preserve that terminal side effect.
            self._write(b"\x1b[?25h")




def _wait_for_replay_ready(path, max_bytes: int, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(1.0)
            connection.connect(str(path))
            connection.sendall(REPLAY_REQUEST_PING)
            header = _recv_exact(connection, 8)
            magic, size = struct.unpack("!4sI", header)
            if magic != REPLAY_PROTOCOL_MAGIC or size != 4:
                raise BackendError("invalid dtach replay readiness response")
            actual = struct.unpack("!I", _recv_exact(connection, 4))[0]
            if actual != max_bytes:
                raise BackendError(
                    f"dtach replay buffer capacity mismatch: expected {max_bytes}, "
                    f"worker has {actual}"
                )
            return
        except (OSError, BackendError) as exc:
            last_error = exc
        finally:
            connection.close()
        time.sleep(0.05)
    detail = f": {last_error}" if last_error else ""
    raise BackendError(f"dtach replay observer readiness timeout{detail}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="action", required=True)
    gate = subparsers.add_parser("gate")
    gate.add_argument("--socket", type=Path, required=True)
    gate.add_argument("--max-bytes", type=int, required=True)
    gate.add_argument("--timeout", type=float, default=15.0)
    gate.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("SSH Hub: replay gate requires a launch command", file=sys.stderr)
        return 2
    try:
        _wait_for_replay_ready(args.socket, args.max_bytes, args.timeout)
        os.execvp(command[0], command)
    except (BackendError, OSError) as exc:
        print(f"SSH Hub replay gate: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

__all__ = ["DtachReplayBuffer", "DtachRawReplayRestorer"]
