"""SH-06 tests: byte preservation, rotation, lifecycle, and private storage."""

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ssh_hub_manager.backends import BackendError
from ssh_hub_manager.config import ConfigError, load_config
from ssh_hub_manager.models import LogSettings
from ssh_hub_manager.session_log import (
    LogError, LogSpec, TextFilter, archive_session, log_status,
    new_instance, prune, rotate_if_due, run_logger, write_chunk,
)
from ssh_hub_manager.backends.tmux import TmuxBackend


@pytest.fixture
def spec(tmp_path):
    return LogSpec(tmp_path / "logs", LogSettings(max_size_mib=1, rotate_seconds=1, retention_days=1))


def test_raw_bytes_and_plain_export(spec):
    instance = new_instance(spec, "lab")
    data = b"\x1b[31mhello\x1b[0m\r\n\x1b]0;title\x07world\n"
    write_chunk(instance, data, spec.settings)
    paths = archive_session(spec, "lab")
    assert len(paths) == 1
    assert paths[0].read_bytes() == data
    assert paths[0].with_suffix(".txt").read_text() == "hello\nworld\n"
    assert paths[0].stat().st_mode & 0o777 == 0o600
    assert instance.stat().st_mode & 0o777 == 0o700
    assert archive_session(spec, "lab") == ()
    write_chunk(instance, b"new", spec.settings)
    assert (instance / "active.raw").read_bytes() == b"new"
    assert paths[0].read_bytes() == data


def test_size_rotation_preserves_order(spec):
    instance = new_instance(spec, "lab")
    data = b"a" * (1024 * 1024) + b"tail"
    write_chunk(instance, data, spec.settings)
    assert (instance / "active.raw").read_bytes() == b"tail"
    archive_session(spec, "lab")
    files = sorted(instance.glob("*.raw"))
    assert len(files) == 2
    assert b"".join(p.read_bytes() for p in files) == data


def test_time_rotation_and_retention(spec):
    instance = new_instance(spec, "lab")
    write_chunk(instance, b"old", spec.settings)
    (instance / "active.started").write_text(str(time.time() - 5))
    rotate_if_due(instance, spec.settings)
    raw, = instance.glob("*.raw")
    write_chunk(instance, b"active", spec.settings)
    old = time.time() - 2 * 86400
    os.utime(raw, (old, old))
    prune(spec, "lab")
    assert not raw.exists() and not raw.with_suffix(".txt").exists()
    assert (instance / "active.raw").read_bytes() == b"active"


def test_eof_archives_without_manual_action(spec):
    instance = new_instance(spec, "lab")
    read_fd, write_fd = os.pipe()
    failures = []
    def record():
        try:
            run_logger(instance, spec, fd=read_fd)
        except Exception as exc:
            failures.append(exc)
        finally:
            os.close(read_fd)
    thread = threading.Thread(target=record, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not (instance / "ready").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (instance / "ready").exists()
        os.write(write_fd, b"final output\r\n")
    finally:
        os.close(write_fd)
        thread.join(5)
    assert not thread.is_alive() and not failures
    assert dict(log_status(spec, "lab"))[instance.name] == "closed"
    assert b"".join(p.read_bytes() for p in instance.glob("*.raw")) == b"final output\r\n"


def test_distinct_session_instances(spec):
    a = new_instance(spec, "lab")
    b = new_instance(spec, "lab")
    write_chunk(a, b"first", spec.settings)
    write_chunk(b, b"second", spec.settings)
    assert a != b
    assert {p.read_bytes() for p in archive_session(spec, "lab")} == {b"first", b"second"}


def test_filter_handles_split_escape_and_utf8():
    f = TextFilter()
    assert f.feed(b"\x1b[3") == ""
    assert f.feed(b"1m\xe4\xb8") == ""
    assert f.feed(b"\xad\x1b[0m\n", final=True) == "中\n"



def test_filter_handles_shell_carriage_return_and_line_erasure():
    f = TextFilter()
    assert f.feed(b"progress 100%\r\x1b[") == ""
    assert f.feed(b"Kprogress 20%\r\n\r\n", final=True) == "progress 20%\n\n"


def test_filter_handles_readline_command_redraw():
    command = b"printf 'SH14_06_MULTI_A_TO_B\\n'"
    raw = (
        b"host:/tmp$ \x1b[7m"
        + command
        + b"\x1b[27m"
        + b"\x08" * len(command)
        + command
        + b"\r\n"
    )
    f = TextFilter()
    assert f.feed(raw[:20]) == ""
    assert f.feed(raw[20:], final=True) == "host:/tmp$ " + command.decode() + "\n"


def test_filter_handles_horizontal_cursor_edits_and_partial_line():
    f = TextFilter()
    assert f.feed(b"abc\b \bd\r\n") == "abd\n"
    assert f.feed(b"abcdef\x1b[3DXY\r\nlast", final=True) == "abcXYf\nlast"


def test_export_text_preserves_raw_and_normalizes_shell_redraw(spec):
    instance = new_instance(spec, "lab")
    command = b"printf 'SH14_06_MULTI_A_TO_B\\n'"
    data = (
        b"progress 100%\r\x1b[Kprogress 20%\r\n"
        + b"host$ \x1b[7m"
        + command
        + b"\x1b[27m"
        + b"\x08" * len(command)
        + command
        + b"\r\n"
        + b"\r\x1b[?2004l\rSH14_06_MULTI_A_TO_B\r\n"
    )

    write_chunk(instance, data, spec.settings)
    raw, = archive_session(spec, "lab")

    assert raw.read_bytes() == data
    assert raw.with_suffix(".txt").read_text() == (
        "progress 20%\n"
        + "host$ "
        + command.decode()
        + "\n"
        + "SH14_06_MULTI_A_TO_B\n"
    )


def test_filter_discards_overlong_csi_without_corrupting_following_text():
    f = TextFilter()
    raw = b"before\x1b[" + b"1" * 100 + b"mvisible\n"
    assert f.feed(raw, final=True) == "beforevisible\n"

def test_insecure_log_directory_and_invalid_name(spec):
    spec.root.mkdir(mode=0o755)
    with pytest.raises(LogError, match="private"):
        new_instance(spec, "lab")
    with pytest.raises(LogError, match="invalid"):
        new_instance(spec, "../escape")


def test_log_config_defaults_and_validation(configured):
    path, config, _, _ = configured
    assert config.log_settings == LogSettings()
    raw = path.read_text()
    path.write_text(raw + "\n[logging]\nmax_size_mib = 2\nrotate_seconds = 10\nretention_days = 3\n")
    assert load_config(path).log_settings == LogSettings(2, 10, 3)
    path.write_text(raw + "\n[logging]\nmax_size_mib = 0\n")
    with pytest.raises(ConfigError, match="max_size_mib"):
        load_config(path)


def test_tmux_log_gate_and_archive_without_relaunch(tmp_path, spec):
    calls = []
    session = False
    instance = None

    def fake(argv, **kwargs):
        nonlocal session, instance
        args = argv[5:]
        calls.append(args)
        op = args[0]
        out = ""
        if op == "list-sessions":
            if not session:
                return subprocess.CompletedProcess(argv, 1, "", "no server running on test")
            out = "lab\t0\n"
        elif op == "new-session":
            session = True
            assert "ssh_hub_manager.session_log gate" in args[-1]
            out = "%7\n"
        elif op == "set-option":
            assert args[1:3] == ["-t", "%7"]
            instance = spec.root / "lab" / args[-1]
        elif op == "pipe-pane":
            assert args[1:4] == ["-O", "-t", "%7"]
            (instance / "status").write_text("recording\n")
            (instance / "status").chmod(0o600)
            (instance / "ready").write_text("ok\n")
        elif op == "show-options":
            assert args[1:3] == ["-t", "%7"]
            out = instance.name + "\n"
        elif op == "display-message":
            out = "%7\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    backend = TmuxBackend(tmp_path / "state", which=lambda _: "tmux", run=fake)
    assert backend.ensure_session("lab", lambda: ["ssh", "user@host"], log=spec)
    new_command = next(args[-1] for args in calls if args[0] == "new-session")
    set_command = next(args for args in calls if args[0] == "set-option")
    assert "ssh_hub_manager.session_log gate" in new_command
    assert set_command[1:3] == ["-t", "%7"]
    assert not (instance / "launch").exists()
    operations = [args[0] for args in calls]
    assert operations.index("new-session") < operations.index("set-option")
    assert operations.index("set-option") < operations.index("pipe-pane")
    assert not backend.ensure_session("lab", lambda: pytest.fail("must not relaunch"), log=spec)
    write_chunk(instance, b"recorded", spec.settings)
    paths = backend.archive("lab", spec)
    assert paths[0].read_bytes() == b"recorded"
    assert ["clear-history", "-t", "%7"] in calls
    assert not any(a[0] == "send-keys" for a in calls)
    assert sum(a[0] == "new-session" for a in calls) == 1
    write_chunk(instance, b"more", spec.settings)
    backend.archive("lab", spec, clear_history=False)
    assert sum(a[0] == "clear-history" for a in calls) == 1

def test_tmux_log_startup_failure_is_marked_and_session_cleaned(tmp_path, spec):
    calls = []
    session = False
    instance = None

    def fake(argv, **kwargs):
        nonlocal session, instance
        args = argv[5:]
        calls.append(args)
        op = args[0]
        out = ""
        if op == "list-sessions":
            if not session:
                return subprocess.CompletedProcess(argv, 1, "", "no server running on test")
            out = "lab\t0\n"
        elif op == "new-session":
            session = True
            assert "ssh_hub_manager.session_log gate" in args[-1]
            out = "%8\n"
        elif op == "set-option":
            assert args[1:3] == ["-t", "%8"]
            instance = spec.root / "lab" / args[-1]
        elif op == "display-message":
            out = "%8\n"
        elif op == "pipe-pane":
            # Simulate a recorder process that fails before publishing ready.
            assert instance is not None
            assert not (instance / "ready").exists()
        elif op == "respawn-pane":
            pytest.fail("SSH gate must not start before recorder readiness")
        elif op == "kill-session":
            session = False
        return subprocess.CompletedProcess(argv, 0, out, "")

    backend = TmuxBackend(
        tmp_path / "state", which=lambda _: "tmux", run=fake,
        logger_ready_timeout=0.01,
    )
    with pytest.raises(BackendError, match="terminal logger readiness timeout"):
        backend.ensure_session("lab", lambda: ["ssh", "user@host"], log=spec)

    assert not session
    assert instance is not None
    assert dict(log_status(spec, "lab"))[instance.name].startswith("failed:")
    assert not (instance / "ready").exists()
    operations = [args[0] for args in calls]
    assert operations.index("pipe-pane") < operations.index("kill-session")
    assert "respawn-pane" not in operations


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux executable is required")
def test_live_tmux_logged_gate_startup_and_pipe_capture(tmp_path, monkeypatch):
    source_root = Path(__file__).resolve().parents[1] / "src"
    existing_pythonpath = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(part for part in (str(source_root), existing_pythonpath) if part),
    )
    spec = LogSpec(
        tmp_path / "logs",
        LogSettings(max_size_mib=1, rotate_seconds=60, retention_days=1),
    )
    backend = TmuxBackend(
        tmp_path / "state",
        logger_ready_timeout=5,
    )
    name = "live-gate-probe"
    marker = "SSH_HUB_GATE_PIPE_CAPTURE"
    instance = None
    try:
        assert backend.ensure_session(
            name,
            lambda: [
                sys.executable,
                "-c",
                f"import time; print({marker!r}, flush=True); time.sleep(15)",
            ],
            log=spec,
        )
        assert backend.health(name) is not None
        instance_dirs = sorted((spec.root / name).iterdir())
        instance = instance_dirs[-1]

        deadline = time.monotonic() + 5
        active = instance / "active.raw"
        while time.monotonic() < deadline:
            if active.exists() and marker.encode() in active.read_bytes():
                break
            time.sleep(0.05)
        assert active.exists()
        assert marker.encode() in active.read_bytes(), (
            "pane output was not captured after the gate execed the test process"
        )
        assert dict(log_status(spec, name))[instance.name] == "recording"

        backend.terminate(name)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if dict(log_status(spec, name)).get(instance.name) == "closed":
                break
            time.sleep(0.05)
        assert dict(log_status(spec, name))[instance.name] == "closed"
    finally:
        try:
            if backend.health(name) is not None:
                backend.terminate(name)
        except BackendError:
            pass
        try:
            backend._control(["kill-server"])
        except BackendError:
            pass
