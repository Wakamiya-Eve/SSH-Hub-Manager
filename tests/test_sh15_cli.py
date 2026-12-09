from __future__ import annotations

from ssh_hub_manager.backends.base import SessionState
from ssh_hub_manager.cli import main
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id


def test_cli_dynamic_session_lifecycle_targets_only_selected_runtime(
    configured, monkeypatch, capsys, tmp_path
):
    import ssh_hub_manager.cli as cli

    path, _, _, _ = configured
    ids = (
        "a83f29d17c4e6b908a2d51f3e7c60942",
        "c194e72b63a18f0d9e572ac4016b8357",
    )
    runtime_names = tuple(
        runtime_name_for_session_id("test-default", value) for value in ids
    )
    references = tuple(f"test-default+{value}" for value in ids)

    class Coordinator:
        history = object()

        def __init__(self):
            self.archives = []

        def archive(self, name, spec, *, clear_history=True, clear_screen=False):
            self.archives.append((name, clear_history, clear_screen))
            return ()

    class Backend:
        def __init__(self):
            self.states = [
                SessionState("test-default", 1),
                SessionState(runtime_names[0], 1),
                SessionState(runtime_names[1], 2),
            ]
            self.coordinator = Coordinator()
            self.detached = []
            self.terminated = []

        def list_sessions(self):
            return tuple(self.states)

        def detach(self, name):
            self.detached.append(name)

        def terminate(self, name):
            self.terminated.append(name)
            self.states = [state for state in self.states if state.name != name]

    backend = Backend()
    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: backend)

    assert main(["--config", str(path), "session-list"]) == 0
    listing = capsys.readouterr().out
    assert "test-default+shared" in listing
    assert references[0] in listing
    assert references[1] in listing

    assert main([
        "--config", str(path), "session-status", references[1]
    ]) == 0
    status = capsys.readouterr().out
    assert references[1] in status
    assert "attached=2" in status
    assert references[0] not in status

    status_queries = []

    def fake_log_status(spec, name):
        status_queries.append(name)
        return (("instance-1", "recording"),)

    monkeypatch.setattr(
        cli.TranscriptService, "status", staticmethod(fake_log_status)
    )
    assert main([
        "--config", str(path), "session-log-status", references[0]
    ]) == 0
    assert status_queries == [runtime_names[0]]
    assert "instance-1 recording" in capsys.readouterr().out

    assert main([
        "--config", str(path), "session-archive", references[0], "--no-clear"
    ]) == 0
    assert backend.coordinator.archives == [(runtime_names[0], False, False)]

    assert main([
        "--config", str(path), "session-detach", references[0]
    ]) == 0
    assert backend.detached == [runtime_names[0]]
    assert any(state.name == runtime_names[1] for state in backend.states)

    assert main([
        "--config", str(path), "session-close", references[1]
    ]) == 0
    assert backend.terminated == [runtime_names[1]]
    assert runtime_names[0] in {state.name for state in backend.states}
    assert runtime_names[1] not in {state.name for state in backend.states}


def test_cli_rejects_invalid_dynamic_reference_without_touching_runtime(
    configured, monkeypatch, capsys
):
    import ssh_hub_manager.cli as cli

    path, _, _, _ = configured

    class Backend:
        def __init__(self):
            self.terminated = []

        def terminate(self, name):
            self.terminated.append(name)

    backend = Backend()
    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: backend)

    assert main([
        "--config", str(path), "session-close", "test-default+not-a-session-id"
    ]) == 1
    assert backend.terminated == []
    assert "invalid Session ID" in capsys.readouterr().err
