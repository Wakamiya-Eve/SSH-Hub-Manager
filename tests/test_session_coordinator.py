from contextlib import nullcontext
from pathlib import Path

import pytest

from ssh_hub_manager.models import LogSettings
from ssh_hub_manager.session_coordinator import SessionCoordinator
from ssh_hub_manager.session_log import LogError, LogSpec, log_status, write_chunk
from ssh_hub_manager.transcript_service import TranscriptService


class FakeRuntime:
    def __init__(self):
        self.sessions = {}
        self.attachments = []
        self.attach_stdout = []

    def lifecycle_lock(self):
        return nullcontext()

    def ensure_session(self, name, launch, *, on_created=None):
        if name in self.sessions:
            return False
        self.sessions[name] = list(launch())
        try:
            if on_created is not None:
                on_created()
        except Exception:
            self.sessions.pop(name, None)
            raise
        return True

    def attach(self, name, *, stdout=None):
        self.attachments.append(name)
        self.attach_stdout.append(stdout)
        return 17

    def detach(self, name):
        self.sessions.pop(name, None)

    def list_sessions(self):
        from ssh_hub_manager.backends.base import SessionState
        return tuple(SessionState(name, 0) for name in self.sessions)

    def terminate(self, name):
        self.sessions.pop(name, None)

    def health(self, name):
        from ssh_hub_manager.backends.base import SessionState
        return SessionState(name, 0) if name in self.sessions else None


class FakeOutputTap:
    def __init__(self, *, publish_ready=True):
        self.publish_ready = publish_ready
        self.calls = []
        self.active = {}

    def attach(self, name, tap_id, command):
        self.calls.append((name, tap_id, list(command)))
        self.active[name] = tap_id
        directory = Path(command[4])
        if self.publish_ready:
            for filename, value in (("status", "recording\n"), ("ready", "ok\n")):
                path = directory / filename
                path.write_text(value)
                path.chmod(0o600)

    def detach(self, name, tap_id=None):
        if tap_id is not None and self.active.get(name) != tap_id:
            raise RuntimeError("tap identity changed")
        self.active.pop(name, None)

    def active_id(self, name):
        return self.active.get(name)


class FakeHistory:
    def __init__(self):
        self.calls = []

    def clear_history(self, name, tap_id, *, clear_screen=False):
        self.calls.append((name, tap_id, clear_screen))


@pytest.fixture
def logging_parts(tmp_path):
    spec = LogSpec(
        tmp_path / "logs",
        LogSettings(max_size_mib=1, rotate_seconds=60, retention_days=1),
    )
    runtime = FakeRuntime()
    tap = FakeOutputTap()
    history = FakeHistory()
    transcripts = TranscriptService(ready_timeout=0.1, poll_interval=0.001)
    coordinator = SessionCoordinator(runtime, tap, transcripts, history=history)
    return spec, runtime, tap, history, transcripts, coordinator


def test_coordinator_gates_first_ssh_launch_until_recorder_ready(logging_parts):
    spec, runtime, tap, _, _, coordinator = logging_parts
    launches = []

    def launch():
        launches.append(True)
        return ["ssh", "-tt", "user@host"]

    assert coordinator.open_session("lab", launch, log_spec=spec) == 17
    command = runtime.sessions["lab"]
    assert command[1:4] == ["-m", "ssh_hub_manager.session_log", "gate"]
    assert command[-3:] == ["ssh", "-tt", "user@host"]
    assert len(tap.calls) == 1
    assert tap.calls[0][2][1:4] == ["-m", "ssh_hub_manager.session_log", "record"]
    assert launches == [True]
    assert runtime.attachments == ["lab"]

    # Existing sessions do not rebuild SSH argv or create another transcript.
    assert coordinator.open_session(
        "lab", lambda: pytest.fail("existing runtime must not relaunch"),
        log_spec=spec,
    ) == 17
    assert len(tap.calls) == 1
    assert launches == [True]


def test_recorder_startup_failure_marks_instance_and_rolls_back_session(tmp_path):
    spec = LogSpec(tmp_path / "logs", LogSettings())
    runtime = FakeRuntime()
    tap = FakeOutputTap(publish_ready=False)
    coordinator = SessionCoordinator(
        runtime, tap, TranscriptService(ready_timeout=0.005, poll_interval=0.001),
    )

    with pytest.raises(LogError, match="readiness timeout"):
        coordinator.open_session("lab", lambda: ["ssh", "user@host"], log_spec=spec)

    assert "lab" not in runtime.sessions
    instances = list((spec.root / "lab").iterdir())
    assert len(instances) == 1
    assert dict(log_status(spec, "lab"))[instances[0].name].startswith("failed:")


def test_transcript_archive_keeps_storage_and_history_policy(logging_parts):
    spec, runtime, tap, history, _, coordinator = logging_parts
    coordinator.ensure_session("lab", lambda: ["ssh", "user@host"], log_spec=spec)
    instance = spec.root / "lab" / tap.active["lab"]
    write_chunk(instance, b"captured output\r\n", spec.settings)

    paths = coordinator.archive("lab", spec)
    assert len(paths) == 1
    assert paths[0].read_bytes() == b"captured output\r\n"
    assert paths[0].with_suffix(".txt").read_text() == "captured output\n"
    assert history.calls == [("lab", tap.active["lab"], False)]

    write_chunk(instance, b"later output", spec.settings)
    coordinator.archive("lab", spec, clear_history=False)
    assert len(history.calls) == 1


def test_archive_refuses_to_clear_when_active_recorder_is_unhealthy(logging_parts):
    spec, runtime, tap, history, _, coordinator = logging_parts
    coordinator.ensure_session("lab", lambda: ["ssh", "user@host"], log_spec=spec)
    instance = spec.root / "lab" / tap.active["lab"]
    status = instance / "status"
    status.write_text("closed\n")
    status.chmod(0o600)

    with pytest.raises(LogError, match="healthy logger"):
        coordinator.archive("lab", spec)

    assert history.calls == []
    assert (instance / "active.raw").exists() is False


def test_runtime_without_output_tap_can_run_unlogged_session():
    runtime = FakeRuntime()
    coordinator = SessionCoordinator(runtime)
    assert coordinator.open_session("plain", lambda: ["ssh", "user@host"]) == 17
    assert runtime.sessions["plain"] == ["ssh", "user@host"]


def test_logged_session_requires_runtime_output_tap(tmp_path):
    spec = LogSpec(tmp_path / "logs", LogSettings())
    runtime = FakeRuntime()
    coordinator = SessionCoordinator(runtime, transcripts=TranscriptService())

    with pytest.raises(LogError, match="no PTY output tap"):
        coordinator.open_session("lab", lambda: ["ssh", "user@host"], log_spec=spec)

    assert "lab" not in runtime.sessions
    instance, = (spec.root / "lab").iterdir()
    assert dict(log_status(spec, "lab"))[instance.name].startswith("failed:")



class FakeTerminalRestorer:
    from ssh_hub_manager.backends.base import TerminalRestoreMode
    mode = TerminalRestoreMode.RAW_REPLAY

    def __init__(self):
        self.events = []

    def gate_launch(self, name, launch):
        self.events.append(("gate_launch", name))
        return ["replay-ready-gate", *launch]

    def prepare(self, name):
        self.events.append(("prepare", name))

    def attach(self, name, live_attach):
        self.events.append(("attach", name))
        return live_attach(-3)


def test_coordinator_runs_backend_restore_gate_prepare_and_attach_in_order():
    runtime = FakeRuntime()
    restorer = FakeTerminalRestorer()
    coordinator = SessionCoordinator(runtime, terminal_restorer=restorer)

    result = coordinator.open_session(
        "lab",
        lambda: ["ssh", "-tt", "user@host"],
    )

    assert result == 17
    assert runtime.sessions["lab"] == [
        "replay-ready-gate", "ssh", "-tt", "user@host"
    ]
    assert restorer.events == [
        ("gate_launch", "lab"),
        ("prepare", "lab"),
        ("attach", "lab"),
    ]
    assert runtime.attachments == ["lab"]
    assert runtime.attach_stdout == [-3]


def test_coordinator_on_ready_runs_after_restore_prepare_and_before_attach():
    runtime = FakeRuntime()
    restorer = FakeTerminalRestorer()
    coordinator = SessionCoordinator(runtime, terminal_restorer=restorer)
    events = []

    def on_ready():
        events.append(("ready", "lab", "lab" in runtime.sessions))

    assert coordinator.open_session(
        "lab", lambda: ["ssh", "user@host"], on_ready=on_ready
    ) == 17
    assert events == [("ready", "lab", True)]
    assert restorer.events == [
        ("gate_launch", "lab"),
        ("prepare", "lab"),
        ("attach", "lab"),
    ]


def test_attach_existing_session_prepares_restore_and_attaches_once():
    runtime = FakeRuntime()
    runtime.sessions["lab"] = ["already-running"]
    restorer = FakeTerminalRestorer()
    coordinator = SessionCoordinator(runtime, terminal_restorer=restorer)

    assert coordinator.attach_existing_session("lab") == 17
    assert restorer.events == [
        ("prepare", "lab"),
        ("attach", "lab"),
    ]
    assert runtime.attachments == ["lab"]


def test_attach_existing_session_refuses_missing_runtime_without_prepare_or_create():
    from ssh_hub_manager.backends.base import BackendError

    runtime = FakeRuntime()
    restorer = FakeTerminalRestorer()
    coordinator = SessionCoordinator(runtime, terminal_restorer=restorer)

    with pytest.raises(BackendError, match="refusing to create a replacement"):
        coordinator.attach_existing_session("missing")

    assert runtime.sessions == {}
    assert runtime.attachments == []
    assert restorer.events == []


def test_coordinator_prepares_existing_session_before_restored_attach():
    runtime = FakeRuntime()
    runtime.sessions["lab"] = ["already-running"]
    restorer = FakeTerminalRestorer()
    coordinator = SessionCoordinator(runtime, terminal_restorer=restorer)

    assert coordinator.open_session(
        "lab",
        lambda: pytest.fail("existing session must not rebuild launch argv"),
    ) == 17
    assert restorer.events == [
        ("prepare", "lab"),
        ("attach", "lab"),
    ]
    assert runtime.attachments == ["lab"]


def test_record_policy_is_bound_once_even_if_template_changes(logging_parts):
    spec, runtime, tap, _, transcripts, _ = logging_parts
    policies = []
    coordinator = SessionCoordinator(runtime, tap, transcripts,
                                     record_policy=lambda name, enabled: policies.append((name, enabled)))
    for name, first, second in (("logged", spec, None), ("plain", None, spec)):
        assert coordinator.ensure_session(name, lambda: ["ssh", "host"], log_spec=first)
        assert not coordinator.ensure_session(name, lambda: pytest.fail("unexpected launch"), log_spec=second)
    assert policies == [("logged", True), ("plain", False)]
