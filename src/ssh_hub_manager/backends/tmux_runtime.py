"""tmux implementation of the backend-neutral SessionRuntime contract."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import shlex
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Sequence

from .base import BackendError, SessionState, validate_session_name


class TmuxSessionRuntime:
    def __init__(self, state_dir: Path, command: str = "tmux", *,
                 which=shutil.which, run=subprocess.run, require_running: bool = False):
        executable = which(command)
        if not executable:
            raise BackendError(f"tmux executable not found: {command}")
        self._run = run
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
        for key in (
            "SSH_HUB_ALLOWED_USER",
            "SSH_HUB_SESSION_MODE",
            "SSH_HUB_RUNTIME_SESSION",
            "SSH_HUB_SESSION_ID",
        ):
            env.pop(key, None)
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

    def ensure_session(self, name: str, launch: Callable[[], Sequence[str]], *,
                       on_created: Callable[[], None] | None = None) -> bool:
        """Create once; run an optional generic hook before releasing the lifecycle lock."""
        validate_session_name(name)
        with self._locked():
            if self.health(name) is not None:
                return False
            argv = list(launch())
            if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
                raise BackendError("invalid launch argv")
            try:
                self._control([
                    "new-session", "-d", "-s", name, "-x", "80", "-y", "24",
                    "exec " + shlex.join(argv),
                ])
                if on_created is not None:
                    on_created()
            except Exception:
                try:
                    self._control(["kill-session", "-t", "=" + name])
                except BackendError:
                    pass
                raise
            return True

    def lifecycle_lock(self):
        """Serialize a multi-step session lifecycle operation across processes."""
        return self._locked()

    def pane_id(self, name: str) -> str:
        validate_session_name(name)
        pane = (self._control([
            "display-message", "-p", "-t", "=" + name + ":", "#{pane_id}",
        ]) or "").strip()
        if not re.fullmatch(r"%\d+", pane):
            raise BackendError("cannot identify session pane")
        return pane

    def attach(self, name: str, *, stdout: int | None = None) -> int:
        validate_session_name(name)
        policy = self._control(["show-options", "-gqv", "@ssh-hub-policy"])
        if (policy or "").strip() != "v1":
            raise BackendError("old or unmanaged tmux server; close its sessions before gateway use")
        try:
            # Inherit the sshd-provided PTY. No timeout: interactive operation.
            return self._run([*self.prefix, "attach-session", "-t", "=" + name],
                             env=self._env(), stdout=stdout, check=False).returncode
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
