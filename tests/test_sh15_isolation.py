from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Lock, RLock
import time

import pytest

from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
from ssh_hub_manager.models import LogSettings
from ssh_hub_manager.session_coordinator import SessionCoordinator
from ssh_hub_manager.session_log import LogSpec, log_status, write_chunk
from ssh_hub_manager.transcript_service import TranscriptService


class FakeRuntime:
    """Thread-safe Runtime double with the same create-once callback contract."""

    def __init__(self):
        self.sessions = {}
        self.attachments = []
        self._lock = RLock()

    def lifecycle_lock(self):
        return self._lock

    def ensure_session(self, name, launch, *, on_created=None):
        with self._lock:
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
        with self._lock:
            if name not in self.sessions:
                raise RuntimeError(f"runtime does not exist: {name}")
            self.attachments.append(name)
        return 17

    def health(self, name):
        with self._lock:
            return object() if name in self.sessions else None


class FakeOutputTap:
    def __init__(self, *, fail_name=None):
        self.fail_name = fail_name
        self.calls = []
        self.active = {}

    def attach(self, name, tap_id, command):
        if name == self.fail_name:
            raise RuntimeError("observer startup failed")
        self.calls.append((name, tap_id, list(command)))
        self.active[name] = tap_id
        directory = Path(command[4])
        for filename, value in (("status", "recording\\n"), ("ready", "ok\\n")):
            path = directory / filename
            path.write_text(value)
            path.chmod(0o600)

    def active_id(self, name):
        return self.active.get(name)

    def detach(self, name, tap_id=None):
        if tap_id is not None and self.active.get(name) != tap_id:
            raise RuntimeError("tap identity changed")
        self.active.pop(name, None)


class FakeRestorer:
    def __init__(self):
        self.prepared = []

    def gate_launch(self, name, launch):
        return list(launch())

    def prepare(self, name):
        self.prepared.append(name)

    def attach(self, name, live_attach):
        return live_attach(None)


def _runtime_names():
    return (
        runtime_name_for_session_id(
            "test-default", "a83f29d17c4e6b908a2d51f3e7c60942"
        ),
        runtime_name_for_session_id(
            "test-default", "c194e72b63a18f0d9e572ac4016b8357"
        ),
    )


def _coordinator(runtime, tap, history=None):
    return SessionCoordinator(
        runtime,
        tap,
        TranscriptService(ready_timeout=0.2, poll_interval=0.001),
        history=history,
        terminal_restorer=FakeRestorer(),
    )


def test_dynamic_runtime_transcripts_raw_text_and_archive_are_isolated(tmp_path):
    name_a, name_b = _runtime_names()
    spec = LogSpec(
        tmp_path / "logs",
        LogSettings(max_size_mib=1, rotate_seconds=60, retention_days=1),
    )
    runtime = FakeRuntime()
    tap = FakeOutputTap()
    coordinator = _coordinator(runtime, tap)

    assert coordinator.open_session(
        name_a, lambda: ["ssh", "target-a"], log_spec=spec
    ) == 17
    assert coordinator.open_session(
        name_b, lambda: ["ssh", "target-b"], log_spec=spec
    ) == 17

    assert set(runtime.sessions) == {name_a, name_b}
    assert {call[0] for call in tap.calls} == {name_a, name_b}
    instance_a = spec.root / name_a / tap.active[name_a]
    instance_b = spec.root / name_b / tap.active[name_b]
    assert instance_a != instance_b

    payload_a = b"runtime A only\\r\\n"
    payload_b = b"runtime B only\\r\\n"
    write_chunk(instance_a, payload_a, spec.settings)
    write_chunk(instance_b, payload_b, spec.settings)

    archived_a = coordinator.archive(name_a, spec, clear_history=False)
    assert len(archived_a) == 1
    assert archived_a[0].parent == instance_a
    assert archived_a[0].read_bytes() == payload_a
    assert archived_a[0].with_suffix(".txt").read_text() == "runtime A only\\n"
    assert not (instance_a / "active.raw").exists()

    # Archiving A must not rotate, rename, export, or otherwise touch B.
    assert (instance_b / "active.raw").read_bytes() == payload_b
    assert dict(log_status(spec, name_b))[tap.active[name_b]] == "recording"

    archived_b = coordinator.archive(name_b, spec, clear_history=False)
    assert len(archived_b) == 1
    assert archived_b[0].parent == instance_b
    assert archived_b[0].read_bytes() == payload_b
    assert archived_b[0].with_suffix(".txt").read_text() == "runtime B only\\n"


def test_concurrent_channels_create_once_per_identity_and_keep_peers_separate(tmp_path):
    name_a, name_b = _runtime_names()
    spec = LogSpec(
        tmp_path / "logs",
        LogSettings(max_size_mib=1, rotate_seconds=60, retention_days=1),
    )
    runtime = FakeRuntime()
    tap = FakeOutputTap()
    coordinator = _coordinator(runtime, tap)
    barrier = Barrier(4)
    count_lock = Lock()
    launch_counts = {name_a: 0, name_b: 0}

    def open_channel(name):
        barrier.wait(timeout=3)

        def launch():
            with count_lock:
                launch_counts[name] += 1
            time.sleep(0.02)
            return ["ssh", name]

        return coordinator.open_session(name, launch, log_spec=spec)

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(open_channel, name_a),
            pool.submit(open_channel, name_a),
            pool.submit(open_channel, name_b),
            pool.submit(open_channel, name_b),
        ]
        assert [future.result(timeout=10) for future in futures] == [17, 17, 17, 17]

    assert launch_counts == {name_a: 1, name_b: 1}
    assert len(tap.calls) == 2
    assert runtime.attachments.count(name_a) == 2
    assert runtime.attachments.count(name_b) == 2
    assert set(runtime.sessions) == {name_a, name_b}


def test_one_runtime_startup_failure_does_not_affect_another(tmp_path):
    name_a, name_b = _runtime_names()
    spec = LogSpec(
        tmp_path / "logs",
        LogSettings(max_size_mib=1, rotate_seconds=60, retention_days=1),
    )
    runtime = FakeRuntime()
    tap = FakeOutputTap(fail_name=name_a)
    coordinator = _coordinator(runtime, tap)

    with pytest.raises(RuntimeError, match="observer startup failed"):
        coordinator.ensure_session(
            name_a, lambda: ["ssh", "target-a"], log_spec=spec
        )

    assert runtime.health(name_a) is None
    failed_status = dict(log_status(spec, name_a))
    assert len(failed_status) == 1
    assert next(iter(failed_status.values())).startswith("failed:")

    assert coordinator.ensure_session(
        name_b, lambda: ["ssh", "target-b"], log_spec=spec
    )
    assert runtime.health(name_b) is not None
    assert dict(log_status(spec, name_b))[tap.active[name_b]] == "recording"
    assert set(runtime.sessions) == {name_b}
