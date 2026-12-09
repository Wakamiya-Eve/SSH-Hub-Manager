from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

from ssh_hub_manager.backends.base import BackendError, SessionState
from ssh_hub_manager.backends.dtach_runtime import DtachSessionRuntime
from ssh_hub_manager.dtach_output import DtachPTYOutputTap, replay_socket_path
from ssh_hub_manager.terminal_replay import DtachReplayBuffer
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id


def _version_run(argv, **kwargs):
    if argv[-1] == "--version":
        return subprocess.CompletedProcess(argv, 0, "dtach - version 0.9\n", "")
    raise AssertionError(f"unexpected command: {argv}")


def _make_socket(path: Path):
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, 0o600)
    server.listen(4)
    server.settimeout(5)
    return server


def _read_exact(connection: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining:
        chunk = connection.recv(remaining)
        if not chunk:
            raise AssertionError("observer disconnected before completing handshake")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def test_dynamic_runtime_replay_and_concurrent_observer_start_are_isolated(
    monkeypatch,
):
    state_dir = Path("/tmp") / f"sh15-{uuid.uuid4().hex[:8]}"
    runtime = DtachSessionRuntime(
        state_dir,
        which=lambda _: "/usr/bin/dtach",
        run=_version_run,
        poll_interval=0.01,
    )
    names = (
        runtime_name_for_session_id(
            "test-default", "a83f29d17c4e6b908a2d51f3e7c60942"
        ),
        runtime_name_for_session_id(
            "test-default", "c194e72b63a18f0d9e572ac4016b8357"
        ),
    )
    monkeypatch.setattr(runtime, "health", lambda name: SessionState(name, 0))

    servers = {name: _make_socket(runtime.socket_path(name)) for name in names}
    payloads = {
        names[0]: b"runtime-A-snapshot|",
        names[1]: b"runtime-B-snapshot|",
    }
    live_payloads = {
        names[0]: b"runtime-A-live|",
        names[1]: b"runtime-B-live|",
    }
    sent = {name: threading.Event() for name in names}
    send_live = {name: threading.Event() for name in names}
    live_sent = {name: threading.Event() for name in names}
    errors = []
    threads = []

    def serve(name):
        try:
            connection, _ = servers[name].accept()
            with connection:
                _read_exact(connection, 10)
                _read_exact(connection, 10)
                connection.sendall(payloads[name])
                sent[name].set()
                if send_live[name].wait(5):
                    connection.sendall(live_payloads[name])
                    live_sent[name].set()
                while connection.recv(1):
                    pass
        except Exception as exc:
            errors.append((name, exc))

    for name in names:
        thread = threading.Thread(target=serve, args=(name,), daemon=True)
        thread.start()
        threads.append(thread)

    spawned = []
    real_popen = runtime._popen

    def counted_popen(argv, **kwargs):
        spawned.append(list(argv))
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(runtime, "_popen", counted_popen)
    output_tap = DtachPTYOutputTap(runtime)
    replay = DtachReplayBuffer(
        runtime,
        output_tap,
        ready_timeout=5,
        poll_interval=0.01,
    )
    streams = []
    try:
        # Two channels race to prepare A; B starts independently.
        with ThreadPoolExecutor(max_workers=3) as pool:
            future_a1 = pool.submit(replay.start, names[0])
            future_a2 = pool.submit(replay.start, names[0])
            future_b = pool.submit(replay.start, names[1])
            tap_a1 = future_a1.result(timeout=10)
            tap_a2 = future_a2.result(timeout=10)
            tap_b = future_b.result(timeout=10)

        assert tap_a1 == tap_a2
        assert tap_a1 != tap_b
        assert len(spawned) == 2
        assert replay_socket_path(runtime, names[0]) != replay_socket_path(
            runtime, names[1]
        )
        assert all(sent[name].wait(3) for name in names)

        deadline = time.monotonic() + 3
        snapshots = {}
        while time.monotonic() < deadline:
            snapshots = {name: replay.snapshot(name) for name in names}
            if all(snapshots[name] == payloads[name] for name in names):
                break
            time.sleep(0.02)
        assert snapshots == payloads

        for name in names:
            stream, initial = replay.open_live_stream(name)
            stream.settimeout(3)
            streams.append((name, stream))
            assert initial == payloads[name]

        for name in names:
            send_live[name].set()
        for name, stream in streams:
            expected = live_payloads[name]
            assert _read_exact(stream, len(expected)) == expected
            assert live_sent[name].wait(2)

        assert replay.snapshot(names[0]) == payloads[names[0]] + live_payloads[names[0]]
        assert replay.snapshot(names[1]) == payloads[names[1]] + live_payloads[names[1]]
    finally:
        for _, stream in streams:
            stream.close()
        for name in names:
            send_live[name].set()
            try:
                replay.stop(name)
                if output_tap.active_id(name) is not None:
                    errors.append((name, "observer remained active after stop"))
            except BackendError as exc:
                errors.append((name, exc))
        for thread in threads:
            thread.join(timeout=6)
        for server in servers.values():
            server.close()
        shutil.rmtree(state_dir, ignore_errors=True)

    assert not errors
    assert all(not thread.is_alive() for thread in threads)
