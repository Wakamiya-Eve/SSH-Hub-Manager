"""Exec a transcript recorder with stdin attached to a dtach observer socket."""

from __future__ import annotations

import argparse
import fcntl
import os
import stat
import sys
from pathlib import Path

from .backends.dtach_runtime import _proc_start_time
from .backends.base import BackendError
from .dtach_output import connect_observer, write_tap_state


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", type=Path, required=True)
    parser.add_argument("--tap-id", required=True)
    parser.add_argument("--lock-file", type=Path, required=True)
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command or any(not isinstance(item, str) or "\x00" in item for item in command):
        print("SSH Hub: invalid recorder command", file=sys.stderr)
        return 2

    lock_fd = -1
    connection = None
    try:
        lock_fd = os.open(
            args.lock_file,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        info = os.fstat(lock_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise BackendError("dtach tap lock must be a private regular file")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackendError("dtach output tap is already active") from exc

        connection = connect_observer(args.socket)
        start_time = _proc_start_time(os.getpid())
        if start_time is None:
            raise BackendError("cannot identify dtach output observer process")
        write_tap_state(
            args.state_file,
            {"tap_id": args.tap_id, "pid": os.getpid(), "start_time": start_time},
        )

        os.dup2(connection.fileno(), 0)
        connection.close()
        connection = None
        os.set_inheritable(lock_fd, True)
        os.execvp(command[0], command)
    except (OSError, BackendError) as exc:
        # A stale state file is removed by active_id after this worker releases
        # the lock. Never unlink another worker's state during a lock race.
        print(f"SSH Hub dtach recorder: {exc}", file=sys.stderr)
        return 1
    finally:
        if connection is not None:
            connection.close()
        if lock_fd >= 0:
            os.close(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
