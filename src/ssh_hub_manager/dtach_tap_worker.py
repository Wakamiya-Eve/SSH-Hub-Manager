"""Attach one dtach observer; exec the transcript recorder or run buffer-only."""

from __future__ import annotations

import argparse
import fcntl
import os
import select
import signal
import socket
import stat
import sys
from pathlib import Path

from .backends.base import BackendError
from .backends.dtach_runtime import _proc_start_time
from .dtach_output import connect_observer, write_tap_state
from .replay_buffer import BoundedReplayBuffer
from .replay_control import ReplayControlHub, prepare_replay_control_socket


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--tap-id", required=True)
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--replay-socket", type=Path, required=True)
    parser.add_argument("--max-replay-bytes", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if any(not isinstance(item, str) or "\x00" in item for item in command):
        print("SSH Hub: invalid recorder command", file=sys.stderr)
        return 2

    lock_fd = -1
    owns_lock = False
    observer = None
    control = None
    hub = None
    stop_requested = False

    def request_stop(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    try:
        buffer = BoundedReplayBuffer(args.max_replay_bytes)
        lock_fd = os.open(
            args.lock_file,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        info = os.fstat(lock_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o077
        ):
            raise BackendError("dtach tap lock must be a private regular file")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owns_lock = True
        except BlockingIOError as exc:
            raise BackendError("dtach output tap is already active") from exc

        start_time = _proc_start_time(os.getpid())
        if start_time is None:
            raise BackendError("cannot identify dtach output observer process")
        write_tap_state(
            args.state_file,
            {"tap_id": args.tap_id, "pid": os.getpid(), "start_time": start_time},
        )

        observer = connect_observer(args.socket)

        if command:
            # The recorder replaces this launcher process, retaining its PID
            # and tap lock. It reads the observer socket as stdin and owns both
            # transcript writing and replay/live fan-out.
            env = os.environ.copy()
            env["SSH_HUB_REPLAY_SOCKET"] = str(args.replay_socket)
            env["SSH_HUB_REPLAY_MAX_BYTES"] = str(args.max_replay_bytes)
            os.dup2(observer.fileno(), 0)
            observer.close()
            observer = None
            os.set_inheritable(lock_fd, True)
            os.execvpe(command[0], command, env)

        # Logging is disabled: this worker owns the bounded buffer and fan-out.
        control = prepare_replay_control_socket(args.replay_socket)
        hub = ReplayControlHub(control, buffer)
        observer.setblocking(False)
        while not stop_requested:
            readers = [observer, control, *hub.readable_clients()]
            writers = list(hub.writable_clients())
            try:
                readable, writable, _ = select.select(
                    readers, writers, [], 0.2
                )
            except InterruptedError:
                continue

            # Process PTY bytes before new LIVE requests. The event-loop order
            # defines the handoff boundary: old bytes enter the snapshot and
            # later bytes enter the live queue.
            if observer in readable:
                try:
                    chunk = observer.recv(65536)
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    break
                if chunk:
                    hub.publish(chunk)

            for client in tuple(hub.readable_clients()):
                if client in readable:
                    hub.check_client(client)

            if control in readable:
                try:
                    hub.accept_one()
                except (OSError, ValueError):
                    # A failed local control request must not stop PTY capture.
                    pass

            for client in writable:
                hub.flush(client)

    except (OSError, BackendError, ValueError) as exc:
        print(f"SSH Hub dtach observer: {exc}", file=sys.stderr)
        return 1
    finally:
        if hub is not None:
            hub.close()
        if observer is not None:
            observer.close()
        if control is not None:
            control.close()
            if owns_lock:
                args.replay_socket.unlink(missing_ok=True)
        if owns_lock:
            args.state_file.unlink(missing_ok=True)
        if lock_fd >= 0:
            os.close(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
