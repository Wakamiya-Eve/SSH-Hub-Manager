from __future__ import annotations

import fcntl
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import ssh_hub_manager.backends as backends
from ssh_hub_manager.backends.base import BackendError, SessionState
from ssh_hub_manager.dtach_output import DtachPTYOutputTap
from ssh_hub_manager.backends.dtach_runtime import DtachSessionRuntime, _proc_start_time
from ssh_hub_manager.models import LogSettings, SessionBackendConfig
from ssh_hub_manager.session_coordinator import SessionCoordinator
from ssh_hub_manager.session_log import LogSpec, log_status
from ssh_hub_manager.transcript_service import TranscriptService


def version_run(argv, **kwargs):
    if argv[-1] == "--version":
        return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
    raise AssertionError(f"unexpected command: {argv}")


def read_exact(connection: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise AssertionError("observer disconnected before sending a complete packet")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def make_socket(path: Path):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, 0o600)
    server.listen(4)
    return server


class FakeSystemd:
    def __init__(self):
        self.active = {}
        self.servers = {}
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        executable = Path(argv[0]).name
        if executable == "dtach" and argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
        if executable == "systemctl" and argv[-1] == "show-environment":
            return subprocess.CompletedProcess(argv, 0, "PATH=/usr/bin\n", "")
        if executable == "systemd-run":
            unit = next(item.split("=", 1)[1] for item in argv if item.startswith("--unit="))
            dtach_argv = argv[argv.index("--") + 1:]
            socket_path = Path(dtach_argv[2])
            server = make_socket(socket_path)
            self.servers[unit] = server
            self.active[unit] = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        if executable == "systemctl" and "is-active" in argv:
            unit = argv[-1]
            active = self.active.get(unit, False)
            return subprocess.CompletedProcess(
                argv, 0 if active else 3, "active\n" if active else "inactive\n", ""
            )
        if executable == "systemctl" and "stop" in argv:
            unit = argv[-1]
            self.active[unit] = False
            server = self.servers.pop(unit, None)
            if server is not None:
                path = Path(server.getsockname())
                server.close()
                path.unlink(missing_ok=True)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected command: {argv}")


@pytest.mark.parametrize(
    ("kind", "backend_attribute"),
    [("dtach", "DtachBackend"), ("tmux", "TmuxBackend")],
)
def test_factory_selects_public_backend_override(
    monkeypatch, tmp_path, kind, backend_attribute
):
    class FakeBackend:
        def __init__(self, state_dir, command, *, require_running=False):
            self.args = (state_dir, command, require_running)

    monkeypatch.setattr(backends, backend_attribute, FakeBackend)
    backend = backends.create_backend(
        SessionBackendConfig(kind, kind),
        tmp_path,
        require_running=True,
    )
    assert isinstance(backend, FakeBackend)
    assert backend.args == (tmp_path, kind, True)


def test_dtach_runtime_environment_drops_gateway_session_identity(tmp_path, monkeypatch):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    for key, value in {
        "SSH_HUB_ALLOWED_USER": "ssh-hub",
        "SSH_HUB_SESSION_MODE": "create",
        "SSH_HUB_RUNTIME_SESSION": "g-test",
        "SSH_HUB_SESSION_ID": "a" * 32,
    }.items():
        monkeypatch.setenv(key, value)

    env = runtime._env()
    assert {
        "SSH_HUB_ALLOWED_USER",
        "SSH_HUB_SESSION_MODE",
        "SSH_HUB_RUNTIME_SESSION",
        "SSH_HUB_SESSION_ID",
    }.isdisjoint(env)


def test_managed_dtach_runtime_create_once_list_and_terminate(tmp_path):
    fake = FakeSystemd()
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=fake,
        require_running=True,
    )
    created = []
    assert runtime.ready()
    assert runtime.ensure_session("lab", lambda: ["/usr/bin/ssh", "user@host"],
                                  on_created=lambda: created.append(True))
    assert created == [True]
    state, = runtime.list_sessions()
    assert state == SessionState("lab", 0)
    assert not runtime.ensure_session(
        "lab", lambda: pytest.fail("existing dtach session must not relaunch")
    )
    launch = next(call for call in fake.calls if Path(call[0]).name == "systemd-run")
    dtach_argv = launch[launch.index("--") + 1:]
    assert dtach_argv[1:5] == ["-N", str(runtime.socket_path("lab")), "-r", "winch"]
    assert dtach_argv[5:] == ["/usr/bin/ssh", "user@host"]

    runtime.terminate("lab")
    assert runtime.health("lab") is None
    assert runtime.list_sessions() == ()


@pytest.mark.parametrize("term", ["xterm", "xterm-256color", "screen-256color"])
def test_managed_dtach_runtime_forwards_frontend_term_to_transient_service(
    tmp_path, monkeypatch, term
):
    class CapturingSystemd(FakeSystemd):
        def __init__(self):
            super().__init__()
            self.launch_argv = None
            self.launch_env = None

        def __call__(self, argv, **kwargs):
            if Path(argv[0]).name == "systemd-run":
                self.launch_argv = list(argv)
                self.launch_env = dict(kwargs["env"])
            return super().__call__(argv, **kwargs)

    monkeypatch.setenv("TERM", term)
    fake = CapturingSystemd()
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=fake,
        require_running=True,
    )

    assert runtime.ensure_session("lab", lambda: ["/usr/bin/ssh", "user@host"])
    assert fake.launch_argv is not None
    assert fake.launch_env is not None
    assert fake.launch_env["TERM"] == term
    assert fake.launch_argv.count("--setenv=TERM") == 1
    assert fake.launch_argv.index("--setenv=TERM") < fake.launch_argv.index("--")

    runtime.terminate("lab")


def test_managed_dtach_runtime_does_not_invent_term_for_missing_caller_value(
    tmp_path, monkeypatch
):
    class CapturingSystemd(FakeSystemd):
        def __init__(self):
            super().__init__()
            self.launch_argv = None
            self.launch_env = None

        def __call__(self, argv, **kwargs):
            if Path(argv[0]).name == "systemd-run":
                self.launch_argv = list(argv)
                self.launch_env = dict(kwargs["env"])
            return super().__call__(argv, **kwargs)

    monkeypatch.delenv("TERM", raising=False)
    fake = CapturingSystemd()
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=fake,
        require_running=True,
    )

    assert runtime.ensure_session("lab", lambda: ["/usr/bin/ssh", "user@host"])
    assert fake.launch_argv is not None
    assert fake.launch_env is not None
    assert "--setenv=TERM" not in fake.launch_argv
    assert "TERM" not in fake.launch_env

    runtime.terminate("lab")


def test_managed_dtach_runtime_rolls_back_when_post_create_hook_fails(tmp_path):
    fake = FakeSystemd()
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=fake,
        require_running=True,
    )

    def fail():
        raise RuntimeError("recorder startup failed")

    with pytest.raises(RuntimeError, match="recorder startup failed"):
        runtime.ensure_session("lab", lambda: ["/usr/bin/ssh", "user@host"], on_created=fail)

    assert runtime.health("lab") is None
    assert fake.active[runtime.session_unit_name("lab")] is False


@pytest.mark.parametrize("name", ["-bad", "a:b", "a.b", "a b", "a;exit", ""])
def test_dtach_rejects_invalid_session_names(tmp_path, name):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    with pytest.raises(BackendError, match="session name"):
        runtime.socket_path(name)


@pytest.mark.parametrize("program", ["", "-bad", "--"])
def test_dtach_rejects_invalid_launch_executable(tmp_path, program):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
        popen=lambda *args, **kwargs: pytest.fail("invalid launch must not start dtach"),
    )
    with pytest.raises(BackendError, match="invalid launch argv"):
        runtime.ensure_session("lab", lambda: [program, "arg"])


def test_manual_dtach_startup_reports_stdout_and_stderr(tmp_path):
    executable = tmp_path / "fake-dtach"
    executable.write_text(
        "#!/bin/sh\nprintf 'dtach startup diagnostic\\n'\n"
        "printf 'additional stderr\\n' >&2\nexit 1\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: str(executable),
        run=version_run,
    )
    with pytest.raises(BackendError, match="dtach exited during startup") as error:
        runtime.ensure_session("lab", lambda: [sys.executable, "-V"])
    assert "exit 1" in str(error.value)
    assert "dtach startup diagnostic" in str(error.value)
    assert "additional stderr" in str(error.value)
    assert runtime.health("lab") is None
    assert not runtime.metadata_path("lab").exists()


def test_dtach_output_tap_passes_raw_bytes_and_does_not_resize_observer(tmp_path, monkeypatch):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))
    server = make_socket(runtime.socket_path("lab"))
    received_packets = []
    payload = b"\x00raw-terminal-output\xff"
    output_file = tmp_path / "captured.raw"
    errors = []

    def serve():
        try:
            connection, _ = server.accept()
            with connection:
                received_packets.append(read_exact(connection, 10))
                received_packets.append(read_exact(connection, 10))
                connection.sendall(payload)
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    tap = DtachPTYOutputTap(runtime)
    command = [
        sys.executable,
        "-c",
        "import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes(sys.stdin.buffer.read())",
        str(output_file),
    ]
    tap.attach("lab", "recording-1", command)

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if output_file.exists():
            try:
                if output_file.read_bytes() == payload:
                    break
            except OSError:
                pass
        time.sleep(0.02)
    thread.join(timeout=2)
    server.close()

    assert not errors
    assert output_file.read_bytes() == payload
    assert struct.unpack("@BBHHHH", received_packets[0]) == (1, 0, 0, 0, 0, 0)
    assert struct.unpack("@BBHHHH", received_packets[1]) == (4, 1, 0, 0, 0, 0)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and tap.active_id("lab") is not None:
        time.sleep(0.02)
    assert tap.active_id("lab") is None


def test_dtach_output_tap_sigterm_closes_recorder_cleanly(tmp_path, monkeypatch):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))
    server = make_socket(runtime.socket_path("lab"))
    attached = threading.Event()
    errors = []
    payload = b"record-before-detach\r\n"

    def serve():
        try:
            connection, _ = server.accept()
            with connection:
                read_exact(connection, 10)
                read_exact(connection, 10)
                connection.sendall(payload)
                attached.set()
                while connection.recv(1):
                    pass
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()

    spec = LogSpec(tmp_path / "logs", LogSettings())
    transcripts = TranscriptService(ready_timeout=5, poll_interval=0.01)
    recording = transcripts.prepare("lab", spec)
    tap = DtachPTYOutputTap(runtime)
    transcripts.start(recording, tap, runtime)

    assert attached.wait(3)
    deadline = time.monotonic() + 3
    active_raw = recording.directory / "active.raw"
    while time.monotonic() < deadline:
        if active_raw.exists() and payload in active_raw.read_bytes():
            break
        time.sleep(0.02)
    assert active_raw.exists() and payload in active_raw.read_bytes()
    tap.detach("lab", recording.directory.name)
    thread.join(timeout=3)
    server.close()

    assert not errors
    assert tap.active_id("lab") is None
    assert dict(log_status(spec, "lab"))[recording.directory.name] == "closed"
    raw_files = list(recording.directory.glob("*.raw"))
    assert len(raw_files) == 1
    assert raw_files[0].read_bytes() == payload


def test_managed_dtach_output_tap_uses_a_transient_user_service(tmp_path, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
        if Path(argv[0]).name == "systemd-run":
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=run,
        require_running=True,
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))
    tap = DtachPTYOutputTap(runtime)
    tap.attach("lab", "recording-1", [sys.executable, "-m", "example_recorder"])

    call = next(item for item in calls if Path(item[0]).name == "systemd-run")
    assert "--unit=ssh-hub-dtach-tap-lab.service" in call
    worker = call[call.index("--") + 1:]
    assert worker[1:3] == ["-m", "ssh_hub_manager.dtach_tap_worker"]
    assert "--socket" in worker and "--state-file" in worker and "--lock-file" in worker


@pytest.mark.skipif(shutil.which("dtach") is None, reason="dtach is not installed")
def test_live_dtach_runtime_records_real_pty_output(tmp_path):
    runtime = DtachSessionRuntime(tmp_path, command=shutil.which("dtach"))
    spec = LogSpec(tmp_path / "logs", LogSettings())
    coordinator = SessionCoordinator(
        runtime,
        DtachPTYOutputTap(runtime),
        TranscriptService(ready_timeout=5, poll_interval=0.01),
    )
    marker = "SSH_HUB_DTACH_LIVE_OUTPUT"

    try:
        assert coordinator.ensure_session(
            "lab",
            lambda: [
                sys.executable,
                "-c",
                "import time; time.sleep(0.15); print(" + repr(marker) + ", flush=True)",
            ],
            log_spec=spec,
        )
        instance = next((spec.root / "lab").iterdir())
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if dict(log_status(spec, "lab")).get(instance.name) == "closed":
                break
            time.sleep(0.05)
        assert dict(log_status(spec, "lab"))[instance.name] == "closed"
        raw_files = list(instance.glob("*.raw"))
        assert raw_files
        assert marker.encode() in b"".join(path.read_bytes() for path in raw_files)
    finally:
        runtime.terminate("lab")


def test_dtach_runtime_tracks_and_detaches_multiple_clients(tmp_path):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    directory = runtime.client_directory("lab")
    clients = []
    try:
        for index in range(2):
            marker = directory / f"client-{index}.lock"
            fd = os.open(
                marker,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
            )
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                pass_fds=(fd,),
            )
            start_time = _proc_start_time(process.pid)
            assert start_time is not None
            os.write(fd, (json.dumps({"pid": process.pid, "start_time": start_time}) + "\n").encode())
            os.close(fd)
            clients.append(process)

        assert runtime._attached_count("lab") == 2
        runtime.detach("lab")
        for process in clients:
            assert process.wait(timeout=3) is not None
        assert runtime._attached_count("lab") == 0
    finally:
        for process in clients:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=2)



class FakeSystemdForAttach:
    def __init__(self):
        self.active = {}
        self.servers = {}
        self.attach_argv = None
        self.attach_kwargs = None

    def __call__(self, argv, **kwargs):
        executable = os.path.basename(argv[0])
        if executable == "dtach" and argv[-1] == "--version":
            return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
        if executable == "systemctl" and argv[-1] == "show-environment":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if executable == "systemd-run":
            unit = next(item.split("=", 1)[1] for item in argv if item.startswith("--unit="))
            command = argv[argv.index("--") + 1:]
            path = command[2]
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(path)
            os.chmod(path, 0o600)
            server.listen(2)
            self.servers[unit] = server
            self.active[unit] = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        if executable == "systemctl" and "is-active" in argv:
            unit = argv[-1]
            active = self.active.get(unit, False)
            return subprocess.CompletedProcess(argv, 0 if active else 3,
                                                "active\n" if active else "inactive\n", "")
        if executable == "systemctl" and "stop" in argv:
            unit = argv[-1]
            self.active[unit] = False
            server = self.servers.pop(unit, None)
            if server:
                path = server.getsockname()
                server.close()
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    def popen(self, argv, **kwargs):
        self.attach_argv = list(argv)
        self.attach_kwargs = dict(kwargs)

        class Process:
            pid = os.getpid()

            @staticmethod
            def wait():
                return 0

        return Process()


def test_dtach_attach_uses_raw_terminal_options(tmp_path):
    fake = FakeSystemdForAttach()
    backend = backends.DtachBackend(
        tmp_path,
        which=lambda name: f"/usr/bin/{name}",
        run=fake,
        popen=fake.popen,
        require_running=True,
    )
    backend.runtime.ensure_session("lab", lambda: ["/usr/bin/ssh", "user@host"])
    # This test isolates dtach's input-only attach flags; the coordinator tests
    # separately verify observer readiness and the RAW replay stream.
    backend.terminal_restorer.prepare = lambda name: None
    backend.terminal_restorer.attach = lambda name, live_attach: live_attach(subprocess.DEVNULL)
    assert backend.attach("lab") == 0
    assert backend.terminal_restorer.mode.value == "raw_replay"
    assert backend.coordinator.terminal_restorer is backend.terminal_restorer
    assert fake.attach_kwargs["stdout"] == subprocess.DEVNULL
    assert fake.attach_argv[1:3] == ["-a", str(backend.runtime.socket_path("lab"))]
    assert fake.attach_argv[3:] == ["-E", "-z", "-r", "winch"]
    backend.terminate("lab")

@pytest.mark.parametrize(
    ("returncode", "version_text"),
    [
        (0, "dtach - version 1.0\n"),
        (0, "dtach - version 0.9.1\n"),
        (0, "dtach - version 0.90\n"),
        (0, "not a dtach version\n"),
        (1, "dtach - version 0.9\n"),
    ],
)
def test_dtach_runtime_rejects_unvalidated_version(tmp_path, returncode, version_text):
    def unsupported_version(argv, **kwargs):
        return subprocess.CompletedProcess(argv, returncode, version_text, "")

    with pytest.raises(BackendError, match="dtach 0.9 is required"):
        DtachSessionRuntime(
            tmp_path,
            which=lambda _: "/usr/bin/dtach",
            run=unsupported_version,
        )


def test_close_guard_runs_under_lock_before_detaching(tmp_path, monkeypatch):
    backend = backends.DtachBackend(tmp_path, which=lambda name: name, run=version_run)
    runtime = backend.runtime
    monkeypatch.setattr(runtime, "_detach_clients_unlocked", lambda name: pytest.fail("detached"))
    monkeypatch.setattr(runtime, "_terminate_unlocked", lambda name: pytest.fail("terminated"))

    def reject_changed_instance():
        with (runtime.directory / "lifecycle.lock").open("rb") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise BackendError("changed")

    with pytest.raises(BackendError, match="changed"):
        backend.terminate("lab", before_stop=reject_changed_instance)
