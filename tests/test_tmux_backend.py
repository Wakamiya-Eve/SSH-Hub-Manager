import subprocess

import pytest

from ssh_hub_manager.backends import BackendError, create_backend
from ssh_hub_manager.backends.tmux import TmuxBackend
from ssh_hub_manager.models import SessionBackendConfig


class FakeTmux:
    def __init__(self):
        self.sessions = {}
        self.calls = []
        self.tap_ids = {}

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        op, *args = argv[5:]
        if op == "list-sessions":
            if not self.sessions:
                return subprocess.CompletedProcess(argv, 1, "", "no server running on test")
            return subprocess.CompletedProcess(argv, 0, "".join(f"{n}\t{c}\n" for n, c in self.sessions.items()), "")
        if op == "show-options":
            if "@ssh-hub-log-instance" in args:
                pane = args[args.index("-t") + 1]
                value = self.tap_ids.get(pane, "")
                return subprocess.CompletedProcess(argv, 0, value + ("\n" if value else ""), "")
            return subprocess.CompletedProcess(argv, 0, "v1\n", "")
        if op == "display-message":
            return subprocess.CompletedProcess(argv, 0, "%4\n", "")
        if op == "set-option":
            pane = args[args.index("-t") + 1]
            self.tap_ids[pane] = args[-1]
        if op == "new-session":
            self.sessions[args[args.index("-s") + 1]] = 0
        if op == "kill-session":
            del self.sessions[args[-1][1:]]
        if op == "detach-client":
            self.sessions[args[-1][1:]] = 0
        return subprocess.CompletedProcess(argv, 0, "", "")


@pytest.fixture
def backend(tmp_path):
    fake = FakeTmux()
    return TmuxBackend(tmp_path, which=lambda _: "/usr/bin/tmux", run=fake), fake


def test_create_once_and_reattach_does_not_build_argv(backend):
    b, fake = backend
    assert b.ensure_session("lab", lambda: ["ssh", "-tt", "user@host"])
    def must_not_launch():
        pytest.fail("existing session must not launch again")
    assert not b.ensure_session("lab", must_not_launch)
    assert b.attach("lab") == 0
    assert b.health("lab").name == "lab"
    assert sum(a[5] == "new-session" for a, _ in fake.calls) == 1
    assert fake.calls[-2][0][-1] == "=lab"


def test_detach_and_terminate(backend):
    b, fake = backend
    b.ensure_session("lab", lambda: ["ssh"])
    fake.sessions["lab"] = 2
    b.detach("lab")
    assert b.health("lab").attached_clients == 0
    b.terminate("lab")
    assert b.health("lab") is None
    b.terminate("lab")


def test_socket_isolation_and_argv_quoting(backend, monkeypatch):
    b, fake = backend
    monkeypatch.setenv("TMUX", "other")
    monkeypatch.setenv("SSH_HUB_ALLOWED_USER", "ssh-hub")
    monkeypatch.setenv("SSH_HUB_SESSION_MODE", "create")
    monkeypatch.setenv("SSH_HUB_RUNTIME_SESSION", "g-test-id")
    monkeypatch.setenv("SSH_HUB_SESSION_ID", "a" * 32)
    b.ensure_session("lab", lambda: ["ssh", "user@host", "echo a; echo b"])
    argv, kwargs = next((a, k) for a, k in fake.calls if a[5] == "new-session")
    assert argv[:5] == ["/usr/bin/tmux", "-S", str(b.socket), "-f", str(b.config_file)]
    assert "set -g prefix None" in b.config_file.read_text()
    assert "unbind-key -a -T root" in b.config_file.read_text()
    assert argv[-1] == "exec ssh user@host 'echo a; echo b'"
    assert "TMUX" not in kwargs["env"]
    assert {
        "SSH_HUB_ALLOWED_USER",
        "SSH_HUB_SESSION_MODE",
        "SSH_HUB_RUNTIME_SESSION",
        "SSH_HUB_SESSION_ID",
    }.isdisjoint(kwargs["env"])


@pytest.mark.parametrize("name", ["-bad", "a:b", "a.b", "a b", "a;exit", ""])
def test_invalid_session_name(backend, name):
    b, _ = backend
    with pytest.raises(BackendError, match="session name"):
        b.ensure_session(name, lambda: ["ssh"])


def test_missing_backend_and_unknown_kind(tmp_path):
    with pytest.raises(BackendError, match="not found"):
        TmuxBackend(tmp_path, which=lambda _: None)
    with pytest.raises(BackendError, match="unsupported"):
        create_backend(SessionBackendConfig("unknown", "unknown"), tmp_path)


def test_unexpected_tmux_failure_is_not_absent(tmp_path):
    def fail(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "permission denied")
    b = TmuxBackend(tmp_path, which=lambda _: "tmux", run=fail)
    with pytest.raises(BackendError, match="permission denied"):
        b.ensure_session("lab", lambda: pytest.fail("must not launch"))


def test_insecure_socket_directory_rejected(tmp_path):
    directory = tmp_path / "tmux"
    directory.mkdir(mode=0o755)
    with pytest.raises(BackendError, match="0700"):
        TmuxBackend(tmp_path, which=lambda _: "tmux")


def test_backend_facade_composes_runtime_and_output_tap(backend):
    from ssh_hub_manager.backends.tmux_runtime import TmuxSessionRuntime
    from ssh_hub_manager.backends.tmux_output import TmuxPTYOutputTap

    b, _ = backend
    assert isinstance(b.runtime, TmuxSessionRuntime)
    assert isinstance(b.output_tap, TmuxPTYOutputTap)
    from ssh_hub_manager.backends.base import TerminalRestoreMode

    assert b.coordinator.runtime is b.runtime
    assert b.coordinator.output_tap is b.output_tap
    assert b.coordinator.terminal_restorer is b.terminal_restorer
    assert b.terminal_restorer.mode is TerminalRestoreMode.NATIVE


def test_tmux_output_tap_attach_detach_and_guarded_history_clear(backend):
    b, fake = backend
    b.ensure_session("lab", lambda: ["ssh", "user@host"])

    b.output_tap.attach("lab", "recording-1", ["python", "-m", "recorder"])
    assert b.output_tap.active_id("lab") == "recording-1"

    b.output_tap.clear_history("lab", "recording-1", clear_screen=True)
    with pytest.raises(BackendError, match="identity changed"):
        b.output_tap.detach("lab", "wrong-instance")
    b.output_tap.detach("lab", "recording-1")

    operations = [args[0] for args in (argv[5:] for argv, _ in fake.calls)]
    assert "pipe-pane" in operations
    assert "clear-history" in operations
    assert "send-keys" in operations
    assert operations.count("pipe-pane") == 2
