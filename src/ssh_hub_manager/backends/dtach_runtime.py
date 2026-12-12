"""dtach implementation of the backend-neutral SessionRuntime contract.

The runtime uses one foreground dtach master per session. In managed mode
those masters are transient systemd *user* services, outside the sshd listener
cgroup, so listener restarts do not terminate persistent shells.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Sequence

from .base import BackendError, SessionState, validate_session_name

DTACH_VERSION = "0.9"


def _private_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = path.lstat()
    except OSError as exc:
        raise BackendError(f"cannot prepare dtach directory {path}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise BackendError(f"dtach directory must be runtime-owned and mode 0700: {path}")


def _proc_start_time(pid: int) -> int | None:
    """Linux /proc starttime (field 22), used to reject stale/reused PIDs."""
    try:
        value = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        fields = value.rsplit(")", 1)[1].strip().split()
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def _process_matches(pid: int, start_time: int) -> bool:
    try:
        value = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        fields = value.rsplit(")", 1)[1].strip().split()
        return fields[0] not in {"Z", "X"} and int(fields[19]) == start_time
    except (OSError, ValueError, IndexError):
        return False


def _read_json(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise BackendError(f"cannot open dtach state file {path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise BackendError(f"dtach state file must be private and runtime-owned: {path}")
        with os.fdopen(fd, "r", encoding="utf-8", closefd=False) as stream:
            try:
                value = json.load(stream)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise BackendError(f"invalid dtach state file: {path}") from exc
        if not isinstance(value, dict):
            raise BackendError(f"invalid dtach state file: {path}")
        return value
    finally:
        os.close(fd)


def _write_json(path: Path, value: dict) -> None:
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
        raise BackendError(f"cannot write dtach state file {path}: {exc}") from exc


def _read_fd_json(fd: int) -> dict:
    os.lseek(fd, 0, os.SEEK_SET)
    raw = os.read(fd, 4096)
    if not raw:
        return {}
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_fd_json(fd: int, value: dict) -> None:
    payload = (json.dumps(value, sort_keys=True) + "\n").encode("utf-8")
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    view = memoryview(payload)
    while view:
        written = os.write(fd, view)
        view = view[written:]
    os.fsync(fd)


class DtachSessionRuntime:
    """Persistent PTY runtime backed by upstream dtach 0.9."""

    def __init__(
        self,
        state_dir: Path,
        command: str = "dtach",
        *,
        which=shutil.which,
        run=subprocess.run,
        popen=subprocess.Popen,
        require_running: bool = False,
        startup_timeout: float = 10.0,
        poll_interval: float = 0.05,
    ):
        executable = which(command)
        if not executable:
            raise BackendError(f"dtach executable not found: {command}")
        if startup_timeout <= 0 or poll_interval <= 0:
            raise ValueError("dtach startup timings must be positive")

        self.executable = executable
        self._run = run
        self._popen = popen
        self.require_running = require_running
        self.startup_timeout = startup_timeout
        self.poll_interval = poll_interval
        self.directory = state_dir / "dtach"
        self.sessions_dir = self.directory / "sessions"
        self.clients_dir = self.directory / "clients"
        self.taps_dir = self.directory / "taps"
        for path in (self.directory, self.sessions_dir, self.clients_dir, self.taps_dir):
            _private_directory(path)

        try:
            version = self._run(
                [self.executable, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"cannot query dtach version: {exc}") from exc
        version_text = (version.stdout or "") + (version.stderr or "")
        if version.returncode or not re.search(
            rf"(?m)^[ \t]*dtach[ \t]+-[ \t]+version[ \t]+{re.escape(DTACH_VERSION)}[ \t]*\r?$",
            version_text,
        ):
            raise BackendError(
                "dtach 0.9 is required (the output observer uses its version-pinned client protocol)"
            )

        self.systemd_run = which("systemd-run") if require_running else None
        self.systemctl = which("systemctl") if require_running else None
        if require_running and (not self.systemd_run or not self.systemctl):
            raise BackendError("managed dtach sessions require systemd-run and systemctl")

        self._processes: dict[str, subprocess.Popen] = {}

    def socket_path(self, name: str) -> Path:
        validate_session_name(name)
        path = self.directory / f"{name}.sock"
        if len(os.fsencode(path)) > 100:
            raise BackendError("dtach socket path too long; configure a shorter state_dir")
        return path

    def metadata_path(self, name: str) -> Path:
        validate_session_name(name)
        return self.sessions_dir / f"{name}.json"

    def client_directory(self, name: str) -> Path:
        validate_session_name(name)
        path = self.clients_dir / name
        _private_directory(path)
        return path

    def tap_unit_name(self, name: str) -> str:
        validate_session_name(name)
        return f"ssh-hub-dtach-tap-{name}.service"

    def session_unit_name(self, name: str) -> str:
        validate_session_name(name)
        return f"ssh-hub-dtach-{name}.service"

    def _env(self) -> dict[str, str]:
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
        if self.require_running:
            runtime_dir = f"/run/user/{os.getuid()}"
            env["XDG_RUNTIME_DIR"] = runtime_dir
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime_dir}/bus"
        return env

    def ready(self) -> bool:
        if not self.require_running:
            return True
        try:
            result = self._run(
                [self.systemctl, "--user", "show-environment"],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def serve(self):
        raise BackendError(
            "dtach has no shared server; managed sessions run as independent transient user services"
        )

    @contextmanager
    def _locked(self):
        path = self.directory / "lifecycle.lock"
        try:
            fd = os.open(
                path,
                os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            raise BackendError(f"cannot open dtach lifecycle lock: {exc}") from exc
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise BackendError("dtach lifecycle lock must be a private regular file")
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def lifecycle_lock(self):
        return self._locked()

    def _socket_exists(self, name: str) -> bool:
        path = self.socket_path(name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise BackendError(f"cannot inspect dtach socket {path}: {exc}") from exc
        if not stat.S_ISSOCK(info.st_mode):
            raise BackendError(f"dtach socket path is not a Unix socket: {path}")
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise BackendError(f"dtach socket must be runtime-owned and private: {path}")
        return True

    def _socket_accepting(self, name: str) -> bool:
        if not self._socket_exists(name):
            return False
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.2)
            probe.connect(str(self.socket_path(name)))
            return True
        except OSError:
            return False
        finally:
            probe.close()

    def _unit_active(self, unit: str) -> bool:
        try:
            result = self._run(
                [self.systemctl, "--user", "is-active", unit],
                env=self._env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise BackendError(f"cannot query dtach user service {unit}: {exc}") from exc
        state = (result.stdout or "").strip()
        if state in {"active", "activating"}:
            return True
        if state in {"inactive", "failed", "deactivating", "unknown"} or result.returncode in {3, 4}:
            return False
        if result.returncode == 0:
            return False
        detail = (result.stderr or state or "systemctl is-active failed").strip()
        raise BackendError(f"cannot query dtach user service {unit}: {detail[:240]}")

    def _metadata_alive(self, metadata: dict) -> bool:
        mode = metadata.get("mode")
        if mode == "process":
            try:
                return _process_matches(int(metadata["pid"]), int(metadata["start_time"]))
            except (KeyError, TypeError, ValueError):
                return False
        if mode == "systemd":
            unit = metadata.get("unit")
            return isinstance(unit, str) and self._unit_active(unit)
        return False

    def _attached_count(self, name: str) -> int:
        directory = self.client_directory(name)
        count = 0
        for path in directory.glob("*.lock"):
            try:
                fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise BackendError(f"cannot inspect dtach client marker {path}: {exc}") from exc
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise BackendError("dtach client marker must be a private regular file")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    count += 1
                else:
                    path.unlink(missing_ok=True)
            finally:
                os.close(fd)
        return count

    def health(self, name: str) -> SessionState | None:
        validate_session_name(name)
        metadata = _read_json(self.metadata_path(name))
        socket_exists = self._socket_exists(name)
        if not metadata:
            if socket_exists:
                raise BackendError("unmanaged dtach socket exists; refusing to attach")
            return None
        if not self._metadata_alive(metadata) or not socket_exists:
            return None
        policy = metadata.get("logging")
        return SessionState(name, self._attached_count(name), policy if type(policy) is bool else None)

    def record_policy(self, name: str, logging: bool, tap_id: str | None) -> None:
        """Called only by the creation hook, inside the runtime lifecycle lock."""
        path = self.metadata_path(name)
        metadata = _read_json(path)
        if not metadata:
            raise BackendError("missing dtach runtime metadata")
        _write_json(path, {**metadata, "logging": logging, "initial_tap_id": tap_id})

    def list_sessions(self) -> tuple[SessionState, ...]:
        states = []
        for path in sorted(self.sessions_dir.glob("*.json")):
            name = path.stem
            validate_session_name(name)
            state = self.health(name)
            if state is not None:
                states.append(state)
        return tuple(states)

    def _cleanup_stale(self, name: str) -> None:
        socket_path = self.socket_path(name)
        if socket_path.exists() or socket_path.is_symlink():
            self._socket_exists(name)
            socket_path.unlink()
        self.metadata_path(name).unlink(missing_ok=True)

    def _start_session(self, name: str, argv: list[str]) -> None:
        socket_path = self.socket_path(name)
        # dtach 0.9 has no -- option terminator; parsing stops at the executable.
        command = [self.executable, "-N", str(socket_path), "-r", "winch", *argv]
        if self.require_running:
            unit = self.session_unit_name(name)
            # A transient systemd user service does not inherit the caller's
            # environment by default. TERM is part of the frontend PTY request;
            # explicitly copy this session's value so downstream OpenSSH can
            # request the same terminal type on the target.
            service_env = self._env()
            systemd_argv = [
                self.systemd_run,
                "--user",
                f"--unit={unit}",
                "--collect",
                "--no-block",
            ]
            if "TERM" in service_env:
                # With no explicit value, systemd-run copies TERM from its
                # own environment (service_env), without hard-coding a type.
                systemd_argv.append("--setenv=TERM")
            systemd_argv.extend([
                "--property=KillMode=control-group",
                "--property=UMask=0077",
                "--",
                *command,
            ])
            try:
                result = self._run(
                    systemd_argv,
                    env=service_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise BackendError(f"cannot start dtach user service: {exc}") from exc
            if result.returncode:
                detail = (result.stderr or result.stdout or "systemd-run failed").strip()
                raise BackendError(f"cannot start dtach session: {detail[:300]}")
            try:
                _write_json(self.metadata_path(name), {"mode": "systemd", "unit": unit})
            except BackendError as original:
                cleanup_error = None
                try:
                    stopped = self._run(
                        [self.systemctl, "--user", "stop", unit],
                        env=self._env(),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    if stopped.returncode and self._unit_active(unit):
                        cleanup_error = (stopped.stderr or stopped.stdout or "systemctl stop failed").strip()
                    deadline = time.monotonic() + 3.0
                    while cleanup_error is None and time.monotonic() < deadline and self._unit_active(unit):
                        time.sleep(self.poll_interval)
                    if cleanup_error is None and self._unit_active(unit):
                        cleanup_error = "unit remained active after stop"
                except (OSError, subprocess.SubprocessError, BackendError) as exc:
                    cleanup_error = str(exc)
                if cleanup_error:
                    raise BackendError(
                        f"{original}; failed to stop unrecorded dtach service {unit}: {cleanup_error}"
                    ) from original
                raise
            return

        try:
            process = self._popen(
                command,
                env=self._env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                close_fds=True,
            )
        except OSError as exc:
            raise BackendError(f"cannot start dtach session: {exc}") from exc
        self._processes[name] = process
        start_time = _proc_start_time(process.pid)
        if start_time is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            raise BackendError("cannot identify newly started dtach process")
        try:
            _write_json(
                self.metadata_path(name),
                {"mode": "process", "pid": process.pid, "start_time": start_time},
            )
        except BackendError:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            raise

    def _wait_socket(self, name: str) -> None:
        deadline = time.monotonic() + self.startup_timeout
        metadata = _read_json(self.metadata_path(name))
        while time.monotonic() < deadline:
            process = self._processes.get(name)
            if process is not None and process.poll() is not None:
                detail = ""
                if process.stdout is not None:
                    try:
                        output, _ = process.communicate(timeout=1)
                    except subprocess.TimeoutExpired as exc:
                        output = exc.output
                    except OSError:
                        output = None
                    detail = (output or b"").decode("utf-8", errors="replace").strip()
                raise BackendError(
                    f"dtach exited during startup (exit {process.returncode})"
                    f"{': ' + detail[:240] if detail else ''}"
                )
            if not self._metadata_alive(metadata):
                raise BackendError("dtach process or user service exited during startup")
            if self._socket_accepting(name):
                if process is not None and process.stdout is not None:
                    process.stdout.close()
                return
            time.sleep(self.poll_interval)
        raise BackendError("dtach socket readiness timeout")

    def ensure_session(
        self,
        name: str,
        launch: Callable[[], Sequence[str]],
        *,
        on_created: Callable[[], None] | None = None,
    ) -> bool:
        validate_session_name(name)
        with self._locked():
            metadata = _read_json(self.metadata_path(name))
            if metadata and self._metadata_alive(metadata):
                deadline = time.monotonic() + self.startup_timeout
                while time.monotonic() < deadline:
                    if self._socket_accepting(name):
                        return False
                    if not self._metadata_alive(metadata):
                        break
                    time.sleep(self.poll_interval)
                if self._metadata_alive(metadata):
                    raise BackendError("dtach session is alive but its socket is not ready")
            elif metadata:
                self._cleanup_stale(name)
            elif self._socket_exists(name):
                raise BackendError("unmanaged dtach socket exists; refusing to replace it")

            argv = list(launch())
            if (
                not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv)
                or not argv[0] or argv[0].startswith("-")
            ):
                raise BackendError("invalid launch argv")
            try:
                self._start_session(name, argv)
                self._wait_socket(name)
                if on_created is not None:
                    on_created()
            except Exception:
                try:
                    self._terminate_unlocked(name)
                except BackendError:
                    pass
                raise
            return True

    def attach(self, name: str, *, stdout: int | None = None) -> int:
        validate_session_name(name)
        if self.health(name) is None:
            raise BackendError(f"dtach session is not running: {name}")
        directory = self.client_directory(name)
        marker = directory / (uuid.uuid4().hex + ".lock")
        try:
            fd = os.open(
                marker,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
        except OSError as exc:
            raise BackendError(f"cannot create dtach client marker: {exc}") from exc
        process = None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            argv = [
                self.executable,
                "-a",
                str(self.socket_path(name)),
                "-E",
                "-z",
                "-r",
                "winch",
            ]
            try:
                process = self._popen(
                    argv,
                    env=self._env(),
                    stdin=None,
                    stdout=stdout,
                    stderr=None,
                    close_fds=True,
                    pass_fds=(fd,),
                )
            except OSError as exc:
                raise BackendError(f"dtach attach failed: {exc}") from exc
            start_time = _proc_start_time(process.pid)
            if start_time is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
                raise BackendError("cannot identify dtach attach process")
            try:
                _write_fd_json(fd, {"pid": process.pid, "start_time": start_time})
            except OSError:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
                raise
            return process.wait()
        finally:
            os.close(fd)
            marker.unlink(missing_ok=True)

    def _detach_clients_unlocked(self, name: str) -> None:
        directory = self.client_directory(name)
        for marker in directory.glob("*.lock"):
            try:
                fd = os.open(marker, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise BackendError("dtach client marker must be a private regular file")
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    state = _read_fd_json(fd)
                    try:
                        pid = int(state["pid"])
                        start_time = int(state["start_time"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if _process_matches(pid, start_time):
                        try:
                            os.kill(pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline:
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            time.sleep(self.poll_interval)
                    else:
                        if _process_matches(pid, start_time):
                            try:
                                os.kill(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                else:
                    marker.unlink(missing_ok=True)
            finally:
                os.close(fd)

    def detach(self, name: str) -> None:
        validate_session_name(name)
        with self._locked():
            self._detach_clients_unlocked(name)

    def _terminate_unlocked(self, name: str) -> None:
        metadata_path = self.metadata_path(name)
        metadata = _read_json(metadata_path)
        if not metadata:
            if self._socket_exists(name):
                raise BackendError("unmanaged dtach socket exists; refusing to terminate it")
            return

        mode = metadata.get("mode")
        if mode == "systemd":
            unit = metadata.get("unit")
            if unit != self.session_unit_name(name):
                raise BackendError("invalid dtach user service metadata")
            try:
                result = self._run(
                    [self.systemctl, "--user", "stop", unit],
                    env=self._env(),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise BackendError(f"cannot stop dtach user service: {exc}") from exc
            if result.returncode and self._unit_active(unit):
                detail = (result.stderr or result.stdout or "systemctl stop failed").strip()
                raise BackendError(f"dtach user service is still active: {detail[:240]}")
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and self._unit_active(unit):
                time.sleep(self.poll_interval)
            if self._unit_active(unit):
                raise BackendError(f"dtach user service did not stop: {unit}")
        elif mode == "process":
            try:
                pid = int(metadata["pid"])
                start_time = int(metadata["start_time"])
            except (KeyError, TypeError, ValueError) as exc:
                raise BackendError("invalid dtach process metadata") from exc
            if _process_matches(pid, start_time):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and _process_matches(pid, start_time):
                    time.sleep(self.poll_interval)
                if _process_matches(pid, start_time):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and _process_matches(pid, start_time):
                        time.sleep(self.poll_interval)
                if _process_matches(pid, start_time):
                    raise BackendError(f"dtach process did not stop: pid {pid}")
        else:
            raise BackendError("unknown dtach session metadata")

        process = self._processes.pop(name, None)
        if process is not None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            finally:
                if process.stdout is not None:
                    process.stdout.close()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and self._socket_exists(name):
            time.sleep(self.poll_interval)
        if self._socket_exists(name):
            self.socket_path(name).unlink()
        metadata_path.unlink(missing_ok=True)


    def terminate(self, name: str, *, before_stop: Callable[[], None] | None = None) -> None:
        validate_session_name(name)
        with self._locked():
            if before_stop is not None:
                before_stop()
            self._detach_clients_unlocked(name)
            self._terminate_unlocked(name)
