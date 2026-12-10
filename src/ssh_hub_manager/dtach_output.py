"""dtach 0.9 output observer shared by RAW replay and optional transcript recording.

One observer connection feeds a bounded in-memory replay buffer and, when
configured, the existing Recorder's stdin. It allocates no second PTY and sends
REDRAW_NONE so it cannot overwrite the real clients' window size.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
from contextlib import contextmanager
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Sequence

from .backends.base import BackendError, validate_session_name
from .backends.dtach_runtime import DtachSessionRuntime, _process_matches, _read_json
from .replay_buffer import DEFAULT_REPLAY_BUFFER_BYTES, BoundedReplayBuffer

# Values and native struct layout from upstream dtach 0.9 dtach.h.
_MSG_ATTACH = 1
_MSG_REDRAW = 4
_REDRAW_NONE = 1
_PACKET_FORMAT = "@BBHHHH"


def connect_observer(socket_path: Path) -> socket.socket:
    """Attach as a read-only client without sending a window-size update."""
    import struct

    if struct.calcsize(_PACKET_FORMAT) != 10:
        raise BackendError("unsupported native dtach client packet layout")
    deadline = time.monotonic() + 5.0
    last_error = None
    while time.monotonic() < deadline:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            connection.settimeout(0.2)
            connection.connect(str(socket_path))
            connection.setblocking(True)
            connection.sendall(struct.pack(_PACKET_FORMAT, _MSG_ATTACH, 0, 0, 0, 0, 0))
            # dtach master returns before applying a winsize for REDRAW_NONE.
            connection.sendall(struct.pack(_PACKET_FORMAT, _MSG_REDRAW, _REDRAW_NONE, 0, 0, 0, 0))
            return connection
        except OSError as exc:
            connection.close()
            last_error = exc
            if exc.errno not in {errno.ENOENT, errno.ECONNREFUSED, errno.EAGAIN, errno.ETIMEDOUT}:
                break
            time.sleep(0.05)
    raise BackendError(f"cannot attach dtach output observer: {last_error}") from last_error


def write_tap_state(path: Path, value: dict) -> None:
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    payload = (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise BackendError(f"cannot write dtach tap state: {exc}") from exc


def _tap_paths(runtime: DtachSessionRuntime, name: str) -> tuple[Path, Path]:
    validate_session_name(name)
    return runtime.taps_dir / f"{name}.lock", runtime.taps_dir / f"{name}.json"


def replay_socket_path(runtime: DtachSessionRuntime, name: str) -> Path:
    validate_session_name(name)
    path = runtime.directory / f"r-{name}.sock"
    if len(os.fsencode(path)) <= 100:
        return path

    # Keep the established path for short names (including the SH14 shared
    # runtime). Dynamic SH15 names can exceed the conservative AF_UNIX path
    # budget after the replay prefix is added, even when the dtach master
    # socket itself still fits. A deterministic 160-bit digest keeps the
    # replay endpoint short and stable across Gateway processes.
    digest = hashlib.sha256(name.encode("ascii")).hexdigest()[:40]
    path = runtime.directory / f"r~{digest}.sock"
    if len(os.fsencode(path)) > 100:
        raise BackendError("dtach replay socket path too long; configure a shorter state_dir")
    return path


class DtachPTYOutputTap:
    """Observe one raw dtach stream for replay and optional transcript recording."""

    def __init__(
        self,
        runtime: DtachSessionRuntime,
        *,
        replay_buffer_bytes: int = DEFAULT_REPLAY_BUFFER_BYTES,
    ):
        self.runtime = runtime
        BoundedReplayBuffer(replay_buffer_bytes)
        self.replay_buffer_bytes = replay_buffer_bytes

    @contextmanager
    def startup_lock(self, name: str):
        """Serialize observer startup for one Runtime across gateway processes."""
        validate_session_name(name)
        path = self.runtime.taps_dir / f"{name}.start.lock"
        try:
            fd = os.open(
                path,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            raise BackendError(f"cannot open dtach output tap startup lock: {exc}") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise BackendError(
                    "dtach output tap startup lock must be a private regular file"
                )
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def attach(self, name: str, tap_id: str, command: Sequence[str]) -> None:
        argv = list(command)
        if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise BackendError("invalid PTY output tap command")
        self._start_worker(name, tap_id, argv, self.replay_buffer_bytes)

    def attach_replay(
        self,
        name: str,
        tap_id: str,
        *,
        max_bytes: int = DEFAULT_REPLAY_BUFFER_BYTES,
    ) -> None:
        """Start the same observer in buffer-only mode, without transcript files."""
        BoundedReplayBuffer(max_bytes)
        self._start_worker(name, tap_id, None, max_bytes)

    def _start_worker(
        self,
        name: str,
        tap_id: str,
        command: Sequence[str] | None,
        max_bytes: int,
    ) -> None:
        validate_session_name(name)
        if not isinstance(tap_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", tap_id):
            raise BackendError("invalid PTY output tap identifier")
        if self.runtime.health(name) is None:
            raise BackendError(f"dtach session is not running: {name}")
        if self.active_id(name) is not None:
            raise BackendError("dtach PTY output tap is already active")

        lock_path, state_path = _tap_paths(self.runtime, name)
        worker = [
            sys.executable,
            "-m",
            "ssh_hub_manager.dtach_tap_worker",
            "--socket",
            str(self.runtime.socket_path(name)),
            "--tap-id",
            tap_id,
            "--lock-file",
            str(lock_path),
            "--state-file",
            str(state_path),
            "--replay-socket",
            str(replay_socket_path(self.runtime, name)),
            "--max-replay-bytes",
            str(max_bytes),
        ]
        if command is not None:
            worker.extend(["--", *command])

        if self.runtime.require_running:
            unit = self.runtime.tap_unit_name(name)
            try:
                result = self.runtime._run(
                    [
                        self.runtime.systemd_run,
                        "--user",
                        f"--unit={unit}",
                        "--collect",
                        "--no-block",
                        "--property=KillMode=control-group",
                        "--property=UMask=0077",
                        "--",
                        *worker,
                    ],
                    env=self.runtime._env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise BackendError(f"cannot start dtach output observer service: {exc}") from exc
            if result.returncode:
                detail = (result.stderr or result.stdout or "systemd-run failed").strip()
                raise BackendError(f"cannot start dtach output observer service: {detail[:300]}")
        else:
            try:
                self.runtime._popen(
                    worker,
                    env=self.runtime._env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                )
            except OSError as exc:
                raise BackendError(f"cannot start dtach output observer: {exc}") from exc

    def active_id(self, name: str) -> str | None:
        validate_session_name(name)
        lock_path, state_path = _tap_paths(self.runtime, name)
        try:
            fd = os.open(lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BackendError(f"cannot inspect dtach output tap: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise BackendError("dtach output tap lock must be a private regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                state = _read_json(state_path)
                value = state.get("tap_id")
                return value if isinstance(value, str) and value else None
            state_path.unlink(missing_ok=True)
            return None
        finally:
            os.close(fd)

    def detach(self, name: str, tap_id: str | None = None) -> None:
        validate_session_name(name)
        active = self.active_id(name)
        if active is None:
            return
        if tap_id is not None and active != tap_id:
            raise BackendError("PTY output tap identity changed")
        _, state_path = _tap_paths(self.runtime, name)
        state = _read_json(state_path)
        try:
            pid = int(state["pid"])
            start_time = int(state["start_time"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BackendError("invalid dtach output tap state") from exc
        if _process_matches(pid, start_time):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.active_id(name) is None:
                state_path.unlink(missing_ok=True)
                return
            time.sleep(self.runtime.poll_interval)

        if _process_matches(pid, start_time):
            try:
                if self.runtime.require_running:
                    os.kill(pid, signal.SIGKILL)
                else:
                    # The unmanaged worker starts a new session; the execed recorder
                    # retains the worker PID and shares this process group.
                    os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        if self.runtime.require_running:
            unit = self.runtime.tap_unit_name(name)
            try:
                result = self.runtime._run(
                    [self.runtime.systemctl, "--user", "stop", unit],
                    env=self.runtime._env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise BackendError(f"cannot stop dtach recorder service: {exc}") from exc
            if result.returncode and self.runtime._unit_active(unit):
                detail = (result.stderr or result.stdout or "systemctl stop failed").strip()
                raise BackendError(f"dtach recorder service is still active: {detail[:240]}")

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.active_id(name) is None:
                state_path.unlink(missing_ok=True)
                return
            time.sleep(self.runtime.poll_interval)
        raise BackendError(f"dtach output tap did not stop for session {name}")


__all__ = ["DtachPTYOutputTap", "connect_observer", "replay_socket_path", "write_tap_state"]
