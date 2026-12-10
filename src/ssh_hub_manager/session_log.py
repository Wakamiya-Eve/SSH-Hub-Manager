"""Private, per-instance terminal transcripts. No SFTP data passes here.

Each write opens active.raw under a file lock. Rotation never renames an open
writer descriptor; a new write always opens the current active file.
"""

from __future__ import annotations

import argparse
import codecs
import fcntl
import os
import re
import select
import signal
import threading
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .models import LogSettings
from .replay_buffer import BoundedReplayBuffer
from .replay_control import ReplayControlHub, prepare_replay_control_socket


class LogError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class LogSpec:
    root: Path
    settings: LogSettings


def _private_dir(path: Path, *, create: bool = True) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise LogError(f"log directory must be private and runtime-owned: {path}")
    return path


def _session_dir(spec: LogSpec, name: str, *, create: bool = True) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
        raise LogError("invalid log session name")
    _private_dir(spec.root, create=create)
    return _private_dir(spec.root / name, create=create)


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ") + "-" + uuid.uuid4().hex[:8]


def new_instance(spec: LogSpec, name: str) -> Path:
    directory = _session_dir(spec, name) / _stamp()
    directory.mkdir(mode=0o700)
    return directory


def _file(path: Path, flags: int):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        os.close(fd)
        raise LogError(f"log file must be private and runtime-owned: {path}")
    return fd


@contextmanager
def _lock(directory: Path):
    _private_dir(directory, create=False)
    fd = _file(directory / "write.lock", os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(path: Path, data: bytes, *, append: bool = False):
    flags = os.O_CREAT | os.O_WRONLY | (os.O_APPEND if append else os.O_TRUNC)
    with os.fdopen(_file(path, flags), "wb") as stream:
        stream.write(data)
        stream.flush()


def _read(path: Path) -> bytes:
    with os.fdopen(_file(path, os.O_RDONLY), "rb") as stream:
        return stream.read()


def _status(directory: Path, value: str):
    # Atomic status updates so a concurrent status query sees a full value.
    temp = directory / ("status-" + uuid.uuid4().hex)
    _write(temp, (value + "\n").encode())
    os.replace(temp, directory / "status")


def mark_startup_failed(directory: Path, detail: str):
    """Record a failed pre-recorder startup without overwriting a live logger."""
    _private_dir(directory, create=False)
    with _lock(directory):
        # Once ready exists, the recorder owns status and will close on EOF.
        if (directory / "ready").exists():
            return
        message = " ".join(str(detail).split())[:240] or "startup failed"
        _status(directory, "failed: " + message)


class TextFilter:
    """Best-effort readable transcript with single-line terminal editing.

    Preserve printable text while applying the common horizontal editing
    operations emitted by interactive shells (CR, backspace, CSI cursor
    movement, and CSI erase/insert/delete). This is deliberately not a VT
    screen emulator: vertical cursor movement and full-screen applications
    remain faithfully available in the original .raw transcript.
    """

    _MAX_CSI_COUNT = 4096
    _MAX_CSI_LENGTH = 64

    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.state = "text"
        self.csi = ""
        self.row: list[str] = []
        self.cursor = 0

    def _put(self, ch: str) -> None:
        if self.cursor > len(self.row):
            self.row.extend(" " for _ in range(self.cursor - len(self.row)))
        if self.cursor == len(self.row):
            self.row.append(ch)
        else:
            self.row[self.cursor] = ch
        self.cursor += 1

    @classmethod
    def _count(cls, params: str, default: int = 1) -> int:
        first = params.split(";", 1)[0] if params else ""
        if not first or not first.isdecimal() or len(first) > 10:
            return default
        value = int(first)
        return min(max(value, 1), cls._MAX_CSI_COUNT)

    def _apply_csi(self, final: str, params: str) -> None:
        # DEC/private modes and other parameter families do not edit text.
        if params.startswith(("?", ">", "!", "<")):
            return

        first = params.split(";", 1)[0] if params else ""

        if final == "K":
            # EL: erase from cursor to end, start to cursor, or the whole row.
            if first in ("", "0"):
                del self.row[self.cursor:]
            elif first == "1":
                end = min(self.cursor + 1, len(self.row))
                self.row[:end] = [" "] * end
            elif first == "2":
                # Erasing a line does not move the terminal cursor.
                self.row.clear()
        elif final in ("C", "a"):
            self.cursor += self._count(params)
        elif final == "D":
            self.cursor = max(0, self.cursor - self._count(params))
        elif final == "G":
            self.cursor = self._count(params) - 1
        elif final == "P":
            del self.row[self.cursor:self.cursor + self._count(params)]
        elif final == "@":
            self.row[self.cursor:self.cursor] = [" "] * self._count(params)
        elif final == "X":
            end = min(len(self.row), self.cursor + self._count(params))
            self.row[self.cursor:end] = [" "] * (end - self.cursor)

    def feed(self, data: bytes, *, final: bool = False) -> str:
        out = []
        for ch in self.decoder.decode(data, final=final):
            if self.state == "text":
                if ch == "\x1b":
                    self.state = "esc"
                elif ch == "\x9b":
                    self.state = "csi"
                    self.csi = ""
                elif ch in "\x90\x9d\x9e\x9f":
                    self.state = "string"
                elif ch == "\r":
                    self.cursor = 0
                elif ch == "\n":
                    out.append("".join(self.row).rstrip(" ") + "\n")
                    self.row = []
                    self.cursor = 0
                elif ch in ("\b", "\x7f"):
                    self.cursor = max(0, self.cursor - 1)
                elif ch == "\t" or ch.isprintable():
                    self._put(ch)
            elif self.state == "esc":
                if ch == "[":
                    self.state = "csi"
                    self.csi = ""
                elif ch in "]P^_X":
                    self.state = "string"
                elif " " <= ch <= "/":
                    self.state = "esc-intermediate"
                else:
                    self.state = "text"
            elif self.state == "esc-intermediate":
                if not " " <= ch <= "/":
                    self.state = "text"
            elif self.state == "csi":
                if "@" <= ch <= "~":
                    self._apply_csi(ch, self.csi)
                    self.csi = ""
                    self.state = "text"
                elif " " <= ch <= "?":
                    if len(self.csi) < self._MAX_CSI_LENGTH:
                        self.csi += ch
                    else:
                        self.csi = ""
                        self.state = "csi-discard"
                else:
                    self.csi = ""
                    self.state = "text"
            elif self.state == "csi-discard":
                if ch == "\x1b":
                    self.state = "esc"
                elif "@" <= ch <= "~":
                    self.state = "text"
            elif self.state == "string":
                if ch in ("\x07", "\x9c"):
                    self.state = "text"
                elif ch == "\x1b":
                    self.state = "string-esc"
            elif self.state == "string-esc":
                if ch == "\\":
                    self.state = "text"
                elif ch != "\x1b":
                    self.state = "string"

        # A final unterminated line is still useful transcript content.
        if final and self.row:
            out.append("".join(self.row).rstrip(" "))
            self.row = []
            self.cursor = 0

        return "".join(out)

def export_text(raw: Path) -> Path:
    output = raw.with_suffix(".txt")
    temp = raw.with_name(raw.stem + "-" + uuid.uuid4().hex + ".tmp")
    parser = TextFilter()
    try:
        with os.fdopen(_file(raw, os.O_RDONLY), "rb") as source, \
                os.fdopen(_file(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w",
                          encoding="utf-8") as target:
            while data := source.read(65536):
                target.write(parser.feed(data))
            target.write(parser.feed(b"", final=True))
            target.flush()
            os.fsync(target.fileno())
        os.replace(temp, output)
    finally:
        temp.unlink(missing_ok=True)
    return output


def _rotate_locked(directory: Path) -> Path | None:
    active = directory / "active.raw"
    if not active.exists() or active.stat().st_size == 0:
        return None
    with os.fdopen(_file(active, os.O_RDWR), "rb+") as stream:
        os.fsync(stream.fileno())
    raw = directory / (_stamp() + ".raw")
    os.replace(active, raw)
    (directory / "active.started").unlink(missing_ok=True)
    # If the export fails, the exact raw bytes remain available.
    export_text(raw)
    return raw


def rotate(directory: Path) -> Path | None:
    with _lock(directory):
        return _rotate_locked(directory)


def write_chunk(directory: Path, data: bytes, settings: LogSettings):
    limit = settings.max_size_mib * 1024 * 1024
    with _lock(directory):
        while data:
            active = directory / "active.raw"
            size = active.stat().st_size if active.exists() else 0
            if size >= limit:
                _rotate_locked(directory)
                continue
            if size == 0:
                _write(directory / "active.started", str(time.time()).encode())
            count = min(len(data), limit - size)
            _write(active, data[:count], append=True)
            data = data[count:]
            if size + count == limit:
                _rotate_locked(directory)


def rotate_if_due(directory: Path, settings: LogSettings):
    with _lock(directory):
        active = directory / "active.raw"
        if not active.exists() or active.stat().st_size == 0:
            return
        started = directory / "active.started"
        since = float(_read(started)) if started.exists() else active.stat().st_mtime
        if time.time() - since >= settings.rotate_seconds:
            _rotate_locked(directory)


def _instances(spec: LogSpec, name: str) -> tuple[Path, ...]:
    try:
        directory = _session_dir(spec, name, create=False)
    except FileNotFoundError:
        return ()
    return tuple(sorted(p for p in directory.iterdir()
                        if re.fullmatch(r"\d{8}T\d{6}\.\d{6}Z-[0-9a-f]{8}", p.name)))


def prune(spec: LogSpec, name: str):
    cutoff = time.time() - spec.settings.retention_days * 86400
    for directory in _instances(spec, name):
        with _lock(directory):
            for raw in directory.glob("*.raw"):
                if raw.name == "active.raw" or not re.fullmatch(
                    r"\d{8}T\d{6}\.\d{6}Z-[0-9a-f]{8}\.raw", raw.name
                ):
                    continue
                if raw.lstat().st_mtime < cutoff:
                    raw.with_suffix(".txt").unlink(missing_ok=True)
                    raw.unlink()


def _archive_instance(directory: Path) -> Path | None:
    raw = rotate(directory)
    # Recover missing text exports from an earlier interrupted rotation.
    with _lock(directory):
        for segment in directory.glob("*.raw"):
            if segment.name != "active.raw" and not segment.with_suffix(".txt").exists():
                export_text(segment)
    return raw


def finalize_instance(spec: LogSpec, name: str, instance: str) -> tuple[bool, int]:
    """After recorder exit, repair only this instance and verify its exports."""
    if not re.fullmatch(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z-[0-9a-f]{8}", instance):
        raise LogError("invalid recorder instance")
    directory = _session_dir(spec, name, create=False) / instance
    _private_dir(directory, create=False)
    _archive_instance(directory)
    with _lock(directory):
        count = 0
        for raw in directory.glob("*.raw"):
            if raw.name == "active.raw":
                if raw.stat().st_size:
                    raise LogError("unarchived transcript bytes remain")
                continue
            os.close(_file(raw.with_suffix(".txt"), os.O_RDONLY | os.O_NONBLOCK))
            count += 1
        clean = _read(directory / "status").strip() == b"closed"
    return clean, count


def archive_session(spec: LogSpec, name: str) -> tuple[Path, ...]:
    paths = []
    for directory in _instances(spec, name):
        raw = _archive_instance(directory)
        if raw is not None:
            paths.append(raw)
    prune(spec, name)
    return tuple(paths)


def log_status(spec: LogSpec, name: str) -> tuple[tuple[str, str], ...]:
    result = []
    for directory in _instances(spec, name):
        with _lock(directory):
            status = directory / "status"
            value = _read(status).decode(errors="replace").strip() if status.exists() else "pending"
            result.append((directory.name, value))
    return tuple(result)


def run_logger(directory: Path, spec: LogSpec, *, fd: int = 0):
    """Consume PTY bytes, maintain optional replay state, and finalize on EOF/SIGTERM."""
    name = directory.parent.name
    stop_requested = False
    can_handle_sigterm = threading.current_thread() is threading.main_thread()
    previous_sigterm = signal.getsignal(signal.SIGTERM) if can_handle_sigterm else None
    replay_server = None
    replay_socket = None
    replay_hub = None

    def request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    if can_handle_sigterm:
        signal.signal(signal.SIGTERM, request_stop)
    try:
        replay_socket_value = os.environ.get("SSH_HUB_REPLAY_SOCKET")
        replay_capacity_value = os.environ.get("SSH_HUB_REPLAY_MAX_BYTES")
        if (replay_socket_value is None) != (replay_capacity_value is None):
            raise LogError("incomplete replay-buffer worker configuration")
        if replay_socket_value is not None:
            try:
                capacity = int(replay_capacity_value)
            except (TypeError, ValueError) as exc:
                raise LogError("invalid replay-buffer capacity") from exc
            replay_buffer = BoundedReplayBuffer(capacity)
            replay_socket = Path(replay_socket_value)
            _private_dir(replay_socket.parent, create=False)
            replay_server = prepare_replay_control_socket(replay_socket)
            replay_hub = ReplayControlHub(replay_server, replay_buffer)

        _private_dir(directory, create=False)
        with _lock(directory):
            _write(directory / "active.raw", b"", append=True)
            _status(directory, "recording")
            _write(directory / "ready", b"ok\n")
        last_maintenance = time.monotonic() - 60
        while not stop_requested:
            readers = [fd]
            writers = []
            if replay_hub is not None:
                readers.extend(
                    [replay_server, *replay_hub.readable_clients()]
                )
                writers.extend(replay_hub.writable_clients())
            try:
                ready, writable, _ = select.select(readers, writers, [], 1)
            except InterruptedError:
                ready, writable = [], []

            # Read and publish PTY bytes before accepting a new LIVE subscriber.
            # This gives every subscriber one exact snapshot/live boundary.
            if fd in ready:
                data = os.read(fd, 65536)
                if not data:
                    break
                if replay_hub is not None:
                    replay_hub.publish(data)
                write_chunk(directory, data, spec.settings)

            if replay_hub is not None:
                for client in tuple(replay_hub.readable_clients()):
                    if client in ready:
                        replay_hub.check_client(client)

                if replay_server in ready:
                    try:
                        replay_hub.accept_one()
                    except (OSError, ValueError):
                        # A failed local control request must not stop capture.
                        pass

                for client in writable:
                    replay_hub.flush(client)

            rotate_if_due(directory, spec.settings)
            if time.monotonic() - last_maintenance >= 60:
                prune(spec, name)
                last_maintenance = time.monotonic()
        rotate(directory)
        _status(directory, "closed")
        prune(spec, name)
    except (OSError, ValueError, LogError) as exc:
        # Never emit protocol/terminal output from a logger. Closing the stream
        # leaves the interactive session alive. Status may be unwritable on ENOSPC.
        try:
            _status(directory, "failed: " + type(exc).__name__)
        except (OSError, LogError):
            pass
        raise
    finally:
        if replay_hub is not None:
            replay_hub.close()
        if replay_server is not None:
            replay_server.close()
        if replay_server is not None and replay_socket is not None:
            try:
                replay_socket.unlink(missing_ok=True)
            except OSError:
                pass
        if can_handle_sigterm:
            signal.signal(signal.SIGTERM, previous_sigterm)


def run_gate(directory: Path, argv: list[str], *, timeout: float = 15):
    """Start downstream SSH only after the pipe consumer is ready."""
    deadline = time.monotonic() + timeout
    while not (directory / "ready").is_file():
        if time.monotonic() >= deadline:
            raise LogError("terminal logger did not become ready; SSH not started")
        time.sleep(0.05)
    if not argv:
        raise LogError("missing downstream command")
    os.execvp(argv[0], argv)


def main(argv=None):
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    record = sub.add_parser("record")
    record.add_argument("directory", type=Path)
    record.add_argument("max_size_mib", type=int)
    record.add_argument("rotate_seconds", type=int)
    record.add_argument("retention_days", type=int)
    gate = sub.add_parser("gate")
    gate.add_argument("directory", type=Path)
    gate.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.action == "gate":
        command = args.command
        if command[:1] == ["--"]:
            command = command[1:]
        try:
            run_gate(args.directory, command)
        except (LogError, OSError) as exc:
            print(f"SSH Hub: {exc}", file=sys.stderr)
            return 1
    else:
        settings = LogSettings(args.max_size_mib, args.rotate_seconds, args.retention_days)
        try:
            run_logger(args.directory, LogSpec(args.directory.parent.parent, settings))
        except (OSError, ValueError, LogError):
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
