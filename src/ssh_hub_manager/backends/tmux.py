"""tmux adapter: a dedicated server socket, explicit lifecycle, no user config."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import shlex
import sys
import stat
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Sequence

from .base import BackendError, SessionState
from ..session_log import (
    LogError, LogSpec, archive_session, log_status, mark_startup_failed, new_instance,
)


def validate_session_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
        raise BackendError("session name must contain 1-64 safe ASCII characters")
    return name


class TmuxBackend:
    def __init__(self, state_dir: Path, command: str = "tmux", *,
                 which=shutil.which, run=subprocess.run, require_running: bool = False,
                 logger_ready_timeout: float = 10.0):
        executable = which(command)
        if not executable:
            raise BackendError(f"tmux executable not found: {command}")
        if logger_ready_timeout <= 0:
            raise ValueError("logger_ready_timeout must be positive")
        self._run = run
        self.logger_ready_timeout = logger_ready_timeout
        self.directory = state_dir / "tmux"
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self.directory.lstat()
        except OSError as exc:
            raise BackendError(f"cannot prepare tmux directory: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise BackendError("tmux directory must be owned by the runtime user and mode 0700")
        self.socket = self.directory / "server.sock"
        if len(os.fsencode(self.socket)) > 103:
            raise BackendError("tmux socket path too long; configure a shorter state_dir")
        self.config_file = self.directory / "managed.conf"
        # A client must never get a Hub shell via tmux's default prefix,
        # command prompt or new-window binding. Control remains local CLI only.
        config_text = (
            "set -g default-shell /bin/sh\n"
            "set -g prefix None\n"
            "set -g prefix2 None\n"
            "unbind-key -a -T prefix\n"
            "unbind-key -a -T root\n"
            "set -g mouse off\n"
            "set -g status off\n"
            "set -g history-limit 10000\n"
            "set -g @ssh-hub-policy v1\n"
        )
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.directory, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(config_text)
            os.replace(temporary, self.config_file)
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise BackendError(f"cannot prepare tmux configuration: {exc}") from exc
        self.prefix = [executable, "-S", str(self.socket), "-f", str(self.config_file)]
        self.require_running = require_running
        if require_running:
            self.prefix.append("-N")

    def serve(self):
        """Run a foreground tmux server in the independent service."""
        if self.socket.exists() or self.socket.is_symlink():
            raise BackendError("tmux socket exists; verify and stop the old server or remove only a confirmed stale socket")
        argv = [*self.prefix[:5], "-D"]
        os.execve(argv[0], argv, self._env())

    def ready(self) -> bool:
        try:
            policy = self._control(["show-options", "-gqv", "@ssh-hub-policy"])
        except BackendError:
            return False
        return (policy or "").strip() == "v1"

    def _env(self):
        env = os.environ.copy()
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        env.pop("SSH_AUTH_SOCK", None)
        return env

    @contextmanager
    def _locked(self):
        try:
            fd = os.open(self.directory / "lifecycle.lock",
                         os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except OSError as exc:
            raise BackendError(f"cannot open lifecycle lock: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise BackendError("lifecycle lock must be a private regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _control(self, args: Sequence[str], *, allow_absent: bool = False):
        try:
            result = self._run([*self.prefix, *args], env=self._env(),
                               capture_output=True, text=True, errors="replace",
                               timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"tmux control operation failed: {exc}") from exc
        if result.returncode:
            detail = (result.stderr or "").strip()
            if allow_absent and (
                detail.startswith("no server running on ")
                or (detail.startswith("error connecting to ") and "No such file or directory" in detail)
                or detail == "no sessions"
            ):
                return None
            raise BackendError(f"tmux {args[0]} failed: {detail[:300]}")
        return result.stdout

    def list_sessions(self) -> tuple[SessionState, ...]:
        output = self._control(["list-sessions", "-F", "#{session_name}\t#{session_attached}"],
                               allow_absent=True)
        states = []
        for line in (output or "").splitlines():
            try:
                name, count = line.split("\t")
                states.append(SessionState(name, int(count)))
            except ValueError as exc:
                raise BackendError("unexpected tmux session listing") from exc
        return tuple(states)

    def health(self, name: str) -> SessionState | None:
        validate_session_name(name)
        return next((item for item in self.list_sessions() if item.name == name), None)

    @staticmethod
    def _bootstrap_argv(instance: Path, argv: Sequence[str]) -> tuple[list[str], Path]:
        """Hold the pane open until its recorder is ready, then exec the gate."""
        marker = instance / "launch"
        script = (
            'marker=$1; shift; '
            'while [ ! -e "$marker" ]; do sleep 0.05; done; '
            'exec "$@"'
        )
        return (
            ["/bin/sh", "-c", script, "ssh-hub-bootstrap", str(marker), *argv],
            marker,
        )

    @staticmethod
    def _release_bootstrap(marker: Path) -> None:
        """Atomically release the pane's bootstrap shell."""
        fd = os.open(
            marker,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            os.write(fd, b"start\n")
            os.fsync(fd)
        finally:
            os.close(fd)

    def ensure_session(self, name: str, launch: Callable[[], Sequence[str]], *,
                       log: LogSpec | None = None) -> bool:
        validate_session_name(name)
        with self._locked():
            if self.health(name) is not None:
                return False
            argv = list(launch())
            if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
                raise BackendError("invalid launch argv")

            instance = None
            marker = None
            pane_argv = argv
            if log is not None:
                instance = new_instance(log, name)
                gate_argv = [
                    sys.executable, "-m", "ssh_hub_manager.session_log",
                    "gate", str(instance), "--", *argv,
                ]
                pane_argv, marker = self._bootstrap_argv(instance, gate_argv)

            command = "exec " + shlex.join(pane_argv)
            args = ["new-session", "-d", "-s", name, "-x", "80", "-y", "24"]
            if instance is not None:
                args.extend(["-P", "-F", "#{pane_id}"])

            if instance is None:
                self._control([*args, command])
                return True

            try:
                # The pane initially runs a stable shell bootstrap. It cannot
                # disappear while the Hub attaches the logger to the pane.
                output = self._control([*args, command])
                pane = (output or "").strip()
                if not re.fullmatch(r"%\d+", pane):
                    raise BackendError("tmux did not return a valid pane ID")

                self._control(["set-option", "-t", "=" + name,
                               "@ssh-hub-log-instance", instance.name])

                settings = log.settings
                logger = shlex.join([
                    sys.executable, "-m", "ssh_hub_manager.session_log",
                    "record", str(instance), str(settings.max_size_mib),
                    str(settings.rotate_seconds), str(settings.retention_days),
                ])
                # pipe-pane expands tmux formats; escape literal #.
                self._control(["pipe-pane", "-O", "-t", pane, logger.replace("#", "##")])

                # Do not start the outbound SSH process until the recorder
                # has opened its files and atomically published readiness.
                deadline = time.monotonic() + self.logger_ready_timeout
                while not (instance / "ready").is_file():
                    if self.health(name) is None:
                        raise BackendError(
                            "tmux bootstrap pane exited before terminal logger became ready"
                        )
                    if time.monotonic() >= deadline:
                        raise BackendError("terminal logger readiness timeout")
                    time.sleep(0.05)

                status_file = instance / "status"
                status = status_file.read_text(encoding="utf-8").strip() if status_file.is_file() else ""
                if status != "recording":
                    raise BackendError(
                        f"terminal logger did not enter recording state: {status or 'unknown'}"
                    )

                # Only now may the pane replace its bootstrap shell with the
                # gate and, after the ready check, the downstream SSH client.
                self._release_bootstrap(marker)
            except Exception as exc:
                try:
                    self._control(["kill-session", "-t", "=" + name])
                except BackendError:
                    pass
                try:
                    mark_startup_failed(instance, f"{type(exc).__name__}: {exc}")
                except (OSError, LogError):
                    pass
                raise
            return True

    def archive(self, name: str, log: LogSpec, *, clear_history: bool = True,
                clear_screen: bool = False) -> tuple[Path, ...]:
        """Rotate persisted data; clear only the identified, recorded pane."""
        validate_session_name(name)
        if clear_screen and not clear_history:
            raise BackendError("clear_screen requires clear_history")
        with self._locked():
            pane = None
            if clear_history and self.health(name) is not None:
                instance = (self._control(["show-options", "-t", "=" + name,
                                           "-qv", "@ssh-hub-log-instance"]) or "").strip()
                if not instance or dict(log_status(log, name)).get(instance) != "recording":
                    raise BackendError("active session has no healthy logger; archive with --no-clear")
                pane = (self._control(["display-message", "-p", "-t", "=" + name + ":",
                                       "#{pane_id}"]) or "").strip()
                if not re.fullmatch(r"%\d+", pane):
                    raise BackendError("cannot identify recorded pane")
            paths = archive_session(log, name)
            if pane is not None:
                # Do not target by session name after rotating: the remote
                # pane might have exited. Never clear a replacement pane.
                self._control(["clear-history", "-t", pane])
                if clear_screen:
                    # Explicit operator opt-in, only when the shell is idle.
                    self._control(["send-keys", "-t", pane, "C-l"])
            return paths

    def attach(self, name: str) -> int:
        validate_session_name(name)
        policy = self._control(["show-options", "-gqv", "@ssh-hub-policy"])
        if (policy or "").strip() != "v1":
            raise BackendError("old or unmanaged tmux server; close its sessions before gateway use")
        try:
            # Inherit the sshd-provided PTY. No timeout: interactive operation.
            return self._run([*self.prefix, "attach-session", "-t", "=" + name],
                             env=self._env(), check=False).returncode
        except OSError as exc:
            raise BackendError(f"tmux attach failed: {exc}") from exc

    def detach(self, name: str) -> None:
        """Detach every attached client, not the downstream shell."""
        validate_session_name(name)
        with self._locked():
            if self.health(name) is not None:
                self._control(["detach-client", "-s", "=" + name])

    def terminate(self, name: str) -> None:
        validate_session_name(name)
        with self._locked():
            if self.health(name) is not None:
                self._control(["kill-session", "-t", "=" + name])
