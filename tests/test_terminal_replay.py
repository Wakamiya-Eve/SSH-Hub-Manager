from __future__ import annotations

import os
import socket
import subprocess
import sys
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
        def open_live_stream(self, name):
            events.append(("open_live_stream", name))
            client, server = socket.socketpair()
            server.sendall(b"live-after-snapshot")
            server.close()
            return client, payload

    def live_attach(stdout):
        events.append(("live_attach", stdout))
        return 23

    restorer = DtachRawReplayRestorer(
        FakeReplayBuffer(),
        write=lambda data: events.append(("write", data)),
    )

    result = restorer.attach("lab", live_attach)

    assert restorer.mode is TerminalRestoreMode.RAW_REPLAY
    assert result == 23
    assert events[0] == ("open_live_stream", "lab")
    assert events[1] == ("write", b"\x1b[H\x1b[J")
    assert events[2] == ("write", payload)
    assert events[3] == ("live_attach", subprocess.DEVNULL)
    assert events[4] == ("write", b"live-after-snapshot")
    assert events[5] == ("write", b"\x1b[?25h")


def test_dtach_raw_replay_restorer_skips_empty_snapshot():
    events = []

    class EmptyReplayBuffer:
        def open_live_stream(self, name):
            client, server = socket.socketpair()
            server.close()
            return client, b""

    def live_attach(stdout):
        events.append(("attach", stdout))
        return 0

    restorer = DtachRawReplayRestorer(
        EmptyReplayBuffer(),
        write=lambda data: events.append(("write", data)),
    )

    assert restorer.attach("lab", live_attach) == 0
    assert events == [
        ("write", b"\x1b[H\x1b[J"),
        ("attach", subprocess.DEVNULL),
        ("write", b"\x1b[?25h"),
    ]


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
    send_live = threading.Event()
    live_sent = threading.Event()
    live_payload = b"output-after-snapshot|"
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
                if send_live.wait(5):
                    connection.sendall(live_payload)
                    live_sent.set()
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
        live_stream, initial_snapshot = replay.open_live_stream("lab")
        try:
            live_stream.settimeout(3)
            assert initial_snapshot == payload
            send_live.set()
            assert read_exact(live_stream, len(live_payload)) == live_payload
            assert live_sent.wait(2)
        finally:
            live_stream.close()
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
    send_live = threading.Event()
    live_sent = threading.Event()
    live_payload = b"recorded-live-output|"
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
                if send_live.wait(5):
                    connection.sendall(live_payload)
                    live_sent.set()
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
        live_stream, initial_snapshot = replay.open_live_stream("lab")
        try:
            live_stream.settimeout(3)
            assert initial_snapshot == payload
            send_live.set()
            assert read_exact(live_stream, len(live_payload)) == live_payload
            assert live_sent.wait(2)
        finally:
            live_stream.close()
        assert payload in active_raw.read_bytes()
        assert accepts == [1]  # replay reused the logger's observer connection
    finally:
        output_tap.detach("lab", recording.directory.name)
        thread.join(timeout=3)
        server.close()

    assert not server_errors
    assert output_tap.active_id("lab") is None
    assert dict(log_status(spec, "lab"))[recording.directory.name] == "closed"



def test_replay_control_live_handoff_is_snapshot_then_ordered_live_bytes(tmp_path):
    import struct

    from ssh_hub_manager.replay_control import (
        ReplayControlHub,
        prepare_replay_control_socket,
    )
    from ssh_hub_manager.replay_buffer import (
        REPLAY_PROTOCOL_MAGIC,
        REPLAY_REQUEST_LIVE,
    )

    buffer = BoundedReplayBuffer(128)
    buffer.append(b"before-attach|")
    server = prepare_replay_control_socket(tmp_path / "replay.sock")
    hub = ReplayControlHub(server, buffer)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(2)
        client.connect(str(tmp_path / "replay.sock"))
        client.sendall(REPLAY_REQUEST_LIVE)
        hub.accept_one()

        for connection in hub.writable_clients():
            hub.flush(connection)

        magic, size = struct.unpack("!4sI", read_exact(client, 8))
        assert magic == REPLAY_PROTOCOL_MAGIC
        snapshot = read_exact(client, size)
        assert snapshot == b"before-attach|"

        # Each publish occurs after the subscriber has been registered. It must
        # follow the snapshot exactly once and in the same order.
        hub.publish(b"live-one|")
        hub.publish(b"live-two|")
        for connection in hub.writable_clients():
            hub.flush(connection)

        assert read_exact(client, len(b"live-one|live-two|")) == b"live-one|live-two|"
    finally:
        client.close()
        hub.close()
        server.close()


def test_replay_control_handoff_boundary_handles_both_event_orders(tmp_path):
    from ssh_hub_manager.replay_control import (
        ReplayControlHub,
        prepare_replay_control_socket,
    )
    from ssh_hub_manager.replay_buffer import REPLAY_REQUEST_LIVE

    # Event order A: observer bytes are processed before LIVE is accepted.
    buffer_a = BoundedReplayBuffer(128)
    server_a = prepare_replay_control_socket(tmp_path / "a.sock")
    hub_a = ReplayControlHub(server_a, buffer_a)
    client_a = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client_a.settimeout(2)
        client_a.connect(str(tmp_path / "a.sock"))
        client_a.sendall(REPLAY_REQUEST_LIVE)
        hub_a.publish(b"before-boundary")
        hub_a.accept_one()
        for connection in hub_a.writable_clients():
            hub_a.flush(connection)
        header = read_exact(client_a, 8)
        import struct
        magic, size = struct.unpack("!4sI", header)
        assert magic == b"SHR1"
        assert read_exact(client_a, size) == b"before-boundary"
    finally:
        client_a.close()
        hub_a.close()
        server_a.close()

    # Event order B: LIVE is accepted before the next observer chunk.
    buffer_b = BoundedReplayBuffer(128)
    server_b = prepare_replay_control_socket(tmp_path / "b.sock")
    hub_b = ReplayControlHub(server_b, buffer_b)
    client_b = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client_b.settimeout(2)
        client_b.connect(str(tmp_path / "b.sock"))
        client_b.sendall(REPLAY_REQUEST_LIVE)
        hub_b.accept_one()
        hub_b.publish(b"after-boundary")
        for connection in hub_b.writable_clients():
            hub_b.flush(connection)
        import struct
        magic, size = struct.unpack("!4sI", read_exact(client_b, 8))
        assert magic == b"SHR1"
        assert read_exact(client_b, size + len(b"after-boundary")) == b"after-boundary"
    finally:
        client_b.close()
        hub_b.close()
        server_b.close()


def test_replay_control_drops_slow_client_instead_of_growing_unbounded_queue(tmp_path):
    from ssh_hub_manager.replay_control import (
        ReplayControlHub,
        prepare_replay_control_socket,
    )
    from ssh_hub_manager.replay_buffer import REPLAY_REQUEST_LIVE

    buffer = BoundedReplayBuffer(16)
    buffer.append(b"12345678")
    server = prepare_replay_control_socket(tmp_path / "slow.sock")
    hub = ReplayControlHub(server, buffer, max_pending_bytes=24)
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(str(tmp_path / "slow.sock"))
        client.sendall(REPLAY_REQUEST_LIVE)
        hub.accept_one()
        assert len(hub.writable_clients()) == 1
        hub.publish(b"more-than-remaining-room")
        assert hub.writable_clients() == ()
        assert hub.readable_clients() == ()
    finally:
        client.close()
        hub.close()
        server.close()




def test_terminal_replay_gate_cli_help_runs_without_starting_gate():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ssh_hub_manager.terminal_replay",
            "gate",
            "--help",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert result.returncode == 0, result.stderr
    assert "--socket" in result.stdout
    assert "--max-bytes" in result.stdout
    assert "--timeout" in result.stdout


def test_dtach_raw_replay_gate_wraps_initial_launch_without_shell_interpolation(tmp_path):
    runtime = DtachSessionRuntime(
        tmp_path,
        which=lambda _: "/usr/bin/dtach",
        run=version_run,
    )
    replay = DtachReplayBuffer(runtime, max_bytes=4096)
    restorer = DtachRawReplayRestorer(replay)

    command = restorer.gate_launch("lab", ["/usr/bin/ssh", "-tt", "user@host"])

    assert command[:4] == [
        sys.executable,
        "-m",
        "ssh_hub_manager.terminal_replay",
        "gate",
    ]
    assert command[command.index("--socket") + 1] == str(
        runtime.directory / "r-lab.sock"
    )
    assert command[command.index("--max-bytes") + 1] == "4096"
    assert command[-4:] == ["--", "/usr/bin/ssh", "-tt", "user@host"]
