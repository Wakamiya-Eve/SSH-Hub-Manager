from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from ssh_hub_manager.backends.base import BackendError, SessionState, TerminalRestoreMode
from ssh_hub_manager.backends.dtach_runtime import DtachSessionRuntime
from ssh_hub_manager.dtach_output import DtachPTYOutputTap
from ssh_hub_manager.replay_buffer import (
    BoundedReplayBuffer,
    DEFAULT_REPLAY_BUFFER_BYTES,
    MAX_REPLAY_BUFFER_BYTES,
)
from ssh_hub_manager.terminal_replay import DtachRawReplayRestorer, DtachReplayBuffer


def version_run(argv, **kwargs):
    if argv[-1] == "--version":
        return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
    raise AssertionError(f"unexpected command: {argv}")


def make_socket(path: Path):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, 0o600)
    server.listen(4)
    return server


def read_exact(connection: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise AssertionError("observer disconnected before completing handshake")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def test_bounded_replay_buffer_enforces_byte_limit():
    buffer = BoundedReplayBuffer(16)
    payload = b"0123456789abcdefghijklmnop"

    buffer.append(payload)

    assert len(buffer) == 16
    assert buffer.snapshot() == payload[-16:]


def test_bounded_replay_buffer_discards_pre_clear_bytes_across_chunks():
    buffer = BoundedReplayBuffer(128)
    buffer.append(b"old shell output\r\n\x1b[H\x1b[")
    buffer.append(b"2Jnew shell output\r\n")

    assert buffer.snapshot() == b"\x1b[H\x1b[2Jnew shell output\r\n"


def test_bounded_replay_buffer_uses_latest_clear_sequence():
    buffer = BoundedReplayBuffer(128)
    buffer.append(
        b"first screen\x1b[H\x1b[2Jsecond screen"
        b"\x1b[2Jthird screen"
    )

    assert buffer.snapshot() == b"\x1b[2Jthird screen"


@pytest.mark.parametrize("value", [0, 7, MAX_REPLAY_BUFFER_BYTES + 1, True, 1.5])
def test_bounded_replay_buffer_rejects_invalid_capacity(value):
    with pytest.raises(ValueError, match="replay buffer size"):
        BoundedReplayBuffer(value)


def test_dtach_raw_replay_restorer_writes_to_client_before_live_attach():
    payload = b"\x1b[H\x1b[2Jprevious shell output\r\n"
    events = []

    class FakeReplayBuffer:
        def snapshot(self, name):
            events.append(("snapshot", name))
            return payload

    restorer = DtachRawReplayRestorer(
        FakeReplayBuffer(),
        write=lambda data: events.append(("write", data)),
    )

    result = restorer.attach(
        "lab",
        lambda: events.append(("live_attach", None)) or 23,
    )

    assert restorer.mode is TerminalRestoreMode.RAW_REPLAY
    assert result == 23
    assert events == [
        ("snapshot", "lab"),
        ("write", payload),
        ("live_attach", None),
    ]


def test_dtach_raw_replay_restorer_skips_empty_snapshot():
    events = []

    class EmptyReplayBuffer:
        def snapshot(self, name):
            return b""

    restorer = DtachRawReplayRestorer(
        EmptyReplayBuffer(),
        write=lambda data: events.append(("write", data)),
    )

    assert restorer.attach("lab", lambda: events.append(("attach", None)) or 0) == 0
    assert events == [("attach", None)]


def test_dtach_replay_buffer_runs_without_transcript_logging(tmp_path, monkeypatch):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
        poll_interval=0.01,
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))

    server = make_socket(runtime.socket_path("lab"))
    payload = b"ordinary shell output\r\n"
    observer_connected = threading.Event()
    sent = threading.Event()
    server_errors = []

    def serve_observer():
        try:
            connection, _ = server.accept()
            with connection:
                # dtach 0.9 MSG_ATTACH and MSG_REDRAW/REDRAW_NONE packets.
                read_exact(connection, 10)
                read_exact(connection, 10)
                observer_connected.set()
                connection.sendall(payload)
                sent.set()
                while connection.recv(1):
                    pass
        except Exception as exc:
            server_errors.append(exc)

    thread = threading.Thread(target=serve_observer, daemon=True)
    thread.start()

    output_tap = DtachPTYOutputTap(runtime, replay_buffer_bytes=DEFAULT_REPLAY_BUFFER_BYTES)
    replay = DtachReplayBuffer(
        runtime,
        output_tap,
        ready_timeout=8,
        poll_interval=0.02,
    )
    try:
        tap_id = replay.start("lab")
        assert tap_id.startswith("replay-")
        assert observer_connected.wait(3)
        assert sent.wait(3)

        deadline = time.monotonic() + 5
        snapshot = b""
        while time.monotonic() < deadline:
            snapshot = replay.snapshot("lab")
            if snapshot == payload:
                break
            time.sleep(0.02)

        assert snapshot == payload
        assert not (tmp_path / "logs").exists()
        assert replay.max_bytes == DEFAULT_REPLAY_BUFFER_BYTES
    finally:
        replay.stop("lab")
        thread.join(timeout=3)
        server.close()

    assert not server_errors
    assert output_tap.active_id("lab") is None


def test_dtach_replay_buffer_rejects_missing_runtime_session(tmp_path):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    replay = DtachReplayBuffer(runtime)

    with pytest.raises(BackendError, match="session is not running"):
        replay.start("missing")


def test_dtach_replay_buffer_reuses_the_transcript_observer(tmp_path, monkeypatch):
    from ssh_hub_manager.models import LogSettings
    from ssh_hub_manager.session_log import LogSpec, log_status
    from ssh_hub_manager.transcript_service import TranscriptService

    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
        poll_interval=0.01,
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))

    server = make_socket(runtime.socket_path("lab"))
    payload = b"logged shell output\r\n"
    accepts = []
    sent = threading.Event()
    server_errors = []

    def serve_observer():
        try:
            connection, _ = server.accept()
            accepts.append(1)
            with connection:
                read_exact(connection, 10)
                read_exact(connection, 10)
                connection.sendall(payload)
                sent.set()
                while connection.recv(1):
                    pass
        except Exception as exc:
            server_errors.append(exc)

    thread = threading.Thread(target=serve_observer, daemon=True)
    thread.start()

    spec = LogSpec(tmp_path / "logs", LogSettings())
    transcripts = TranscriptService(ready_timeout=5, poll_interval=0.01)
    recording = transcripts.prepare("lab", spec)
    output_tap = DtachPTYOutputTap(runtime)
    replay = DtachReplayBuffer(runtime, output_tap, ready_timeout=8, poll_interval=0.02)

    try:
        transcripts.start(recording, output_tap, runtime)
        assert sent.wait(3)
        assert replay.start("lab") == recording.directory.name

        deadline = time.monotonic() + 5
        snapshot = b""
        active_raw = recording.directory / "active.raw"
        while time.monotonic() < deadline:
            snapshot = replay.snapshot("lab")
            if snapshot == payload and active_raw.exists() and payload in active_raw.read_bytes():
                break
            time.sleep(0.02)

        assert snapshot == payload
        assert payload in active_raw.read_bytes()
        assert accepts == [1]  # replay reused the logger's observer connection
    finally:
        output_tap.detach("lab", recording.directory.name)
        thread.join(timeout=3)
        server.close()

    assert not server_errors
    assert output_tap.active_id("lab") is None
    assert dict(log_status(spec, "lab"))[recording.directory.name] == "closed"
