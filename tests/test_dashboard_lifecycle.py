import os
from dataclasses import replace
from unittest.mock import Mock

import pytest

from ssh_hub_manager.backends import BackendError, SessionState
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
from ssh_hub_manager.models import InitProfile
from ssh_hub_manager.profiles import build_profile_command
from ssh_hub_manager.session_log import LogSpec, new_instance, run_logger, write_chunk


@pytest.fixture
def dashboard(configured):
    config = configured[1]
    profile = InitProfile("work", cwd="~/workspace")
    session = replace(config.sessions["test-default"], backend="dtach",
                      init_profile="work", listen_port=2201)
    config = replace(
        config, hub=replace(config.hub, listen_hosts=("192.0.2.1", "192.0.2.2")),
        session_backend=replace(config.session_backend, kind="dtach", command="dtach"),
        sessions={session.name: session}, init_profiles={"work": profile},
    )
    return DashboardService(config, Mock())


@pytest.mark.parametrize("logging", [True, False])
def test_create_independent_detached_shells(dashboard, logging, monkeypatch):
    service, backend = dashboard, dashboard.backend
    session = replace(service.config.sessions["test-default"], logging=logging)
    service.config = replace(service.config, sessions={session.name: session})
    monkeypatch.setenv("SSH_HUB_X11_FORWARDING", "1")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/not/a/client")
    monkeypatch.setattr("ssh_hub_manager.dashboard.service.pwd.getpwuid",
                        lambda uid: Mock(pw_name="hub-user"))

    def ensure(name, launch, *, log_spec):
        argv = launch()
        assert "-tt" in argv and "-X" not in argv
        assert str(service.config.targets["test"].identity_file) in argv
        assert "StrictHostKeyChecking=yes" in argv
        assert argv[-1] == build_profile_command(service.config.init_profiles["work"])
        expected = LogSpec(service.config.hub.log_dir, service.config.log_settings)
        assert log_spec == (expected if logging else None)
        return True

    backend.coordinator.ensure_session.side_effect = ensure
    backend.health.side_effect = lambda name: SessionState(name, 0)
    a, b = [service.create_session(session.name) for _ in range(2)]
    assert a["session_id"] != b["session_id"]
    assert a["runtime_name"] == runtime_name_for_session_id(session.name, a["session_id"])
    assert a["session_ref"] == session.name + "+" + a["session_id"]
    assert a["resume_username"] == "hub-user+" + a["session_id"]
    assert a["listen_hosts"] == service.config.hub.listen_hosts and a["listen_port"] == 2201
    assert a["attached_clients"] == 0 and a["runtime_alive"]
    backend.coordinator.open_session.assert_not_called()
    backend.attach.assert_not_called()


def test_create_checks_policy_before_launch(dashboard):
    config = dashboard.config
    with pytest.raises(ValueError, match="unknown"):
        dashboard.create_session("test-default+shared")
    dashboard.config = replace(config, targets={"test": replace(config.targets["test"], enabled=False)})
    with pytest.raises(ValueError, match="disabled"):
        dashboard.create_session("test-default")
    provider = replace(config.credential_providers["hub_local"], kind="forwarded_agent")
    dashboard.config = replace(config, credential_providers={"hub_local": provider})
    with pytest.raises(ValueError, match="forwarded_agent"):
        dashboard.create_session("test-default")
    dashboard.backend.coordinator.ensure_session.assert_not_called()


def test_failed_create_never_claims_or_terminates_existing_runtime(dashboard):
    backend = dashboard.backend
    ensure = backend.coordinator.ensure_session
    ensure.return_value = False
    with pytest.raises(BackendError, match="already exists"):
        dashboard.create_session("test-default")
    ensure.return_value = True
    backend.health.return_value = None
    with pytest.raises(BackendError, match="exited"):
        dashboard.create_session("test-default")
    ensure.side_effect = BackendError("startup failed")
    with pytest.raises(BackendError, match="startup failed"):
        dashboard.create_session("test-default")
    backend.terminate.assert_not_called()


@pytest.fixture
def live(dashboard):
    name = runtime_name_for_session_id("test-default", "a" * 32)
    ref = "test-default+" + "a" * 32
    states = {name: SessionState(name, 2), "test-default": SessionState("test-default", 1)}
    backend = dashboard.backend
    backend.health.side_effect = states.get

    def terminate(key, *, before_stop):
        before_stop()
        states.pop(key)

    backend.terminate.side_effect = terminate
    backend.output_tap.active_id.return_value = None
    return dashboard, name, ref, states


def test_detach_keeps_shell_and_reports_fresh_count(live):
    service, name, ref, states = live
    backend = service.backend
    backend.detach.side_effect = lambda key: states.update({key: SessionState(key, 0)})
    row = service.detach_session(ref)
    assert row["runtime_alive"] and row["attached_clients"] == 0
    assert row["session_ref"] == ref and states["test-default"].attached_clients == 1
    backend.detach.assert_called_once_with(name)
    backend.terminate.assert_not_called()
    backend.output_tap.detach.assert_not_called()


def test_require_explicit_live_reference(live):
    service, name, ref, states = live
    for invalid in ("test-default", name, "../other", "test-default+bad"):
        with pytest.raises(ValueError):
            service.close_and_archive(invalid)
    del states[name]
    for action in (service.detach_session, service.close_and_archive):
        with pytest.raises(LookupError):
            action(ref)
    service.backend.terminate.assert_not_called()
    service.backend.detach.assert_not_called()


def test_close_waits_for_real_recorder_eof_and_keeps_peer(live):
    service, name, ref, states = live
    spec = LogSpec(service.config.hub.log_dir, service.config.log_settings)
    directory = new_instance(spec, name)
    data = b"\x1b[31mlast output\x1b[0m\n"
    polls = iter([directory.name, directory.name, directory.name, None])

    def active(key):
        assert key == name
        value = next(polls)
        if value is None:
            assert name not in states
            r, w = os.pipe()
            os.write(w, data)
            os.close(w)
            try:
                run_logger(directory, spec, fd=r)
            finally:
                os.close(r)
            # Simulate an interrupted TXT export. The stored RAW is authoritative.
            next(directory.glob("*.txt")).unlink()
        return value

    service.backend.output_tap.active_id.side_effect = active
    assert service.close_and_archive(ref) == dict(
        session_ref=ref, runtime_closed=True, archive_status="complete", archived_txt_count=1,
    )
    assert list(states) == ["test-default"]
    assert next(directory.glob("*.raw")).read_bytes() == data
    row, = service.list_logs()
    assert service.read_log(row["log_id"])["text"] == "last output\n"
    with pytest.raises(LookupError):
        service.close_and_archive(ref)
    service.backend.detach.assert_not_called()


def test_close_never_rotates_while_recorder_still_owns_tap(live):
    service, name, ref, _ = live
    spec = LogSpec(service.config.hub.log_dir, service.config.log_settings)
    directory = new_instance(spec, name)
    write_chunk(directory, b"pending", spec.settings)
    service.backend.output_tap.active_id.return_value = directory.name
    result = service.close_and_archive(ref, timeout=0)
    assert result["runtime_closed"] and result["archive_status"] == "pending"
    assert (directory / "active.raw").read_bytes() == b"pending"
    assert not list(directory.glob("*.txt"))


def test_interrupted_capture_repairs_only_selected_shared_instance(live):
    service, name, _, states = live
    spec = LogSpec(service.config.hub.log_dir, service.config.log_settings)
    previous, current = [new_instance(spec, "test-default") for _ in range(2)]
    write_chunk(previous, b"unrelated", spec.settings)
    write_chunk(current, b"partial", spec.settings)
    status = current / "status"
    status.write_text("failed: OSError\n")
    status.chmod(0o600)
    service.backend.output_tap.active_id.side_effect = [current.name, current.name, None]
    result = service.close_and_archive("test-default+shared")
    assert result["runtime_closed"] and result["archive_status"] == "incomplete"
    assert result["archived_txt_count"] == 1
    assert next(current.glob("*.txt")).read_text() == "partial"
    assert (previous / "active.raw").read_bytes() == b"unrelated"
    assert name in states


def test_disabled_logging_and_replay_only(live):
    service, _, ref, _ = live
    session = replace(service.config.sessions["test-default"], logging=False)
    service.config = replace(service.config, sessions={session.name: session})
    service.backend.output_tap.active_id.side_effect = ["replay-buffer", "replay-buffer", None]
    result = service.close_and_archive(ref)
    assert result["archive_status"] == "disabled" and result["archived_txt_count"] == 0
    assert not service.config.hub.log_dir.exists()


def test_missing_recorder_does_not_claim_archive_success(live):
    service, _, ref, _ = live
    result = service.close_and_archive(ref)
    assert result["runtime_closed"] and result["archive_status"] == "failed"


def test_termination_failure_never_claims_closed(live):
    service, _, ref, _ = live
    service.backend.terminate.side_effect = None
    with pytest.raises(BackendError, match="still present"):
        service.close_and_archive(ref)


def test_replaced_shared_instance_is_not_terminated(live):
    service, _, _, states = live
    service.backend.output_tap.active_id.side_effect = ["older", "newer"]
    with pytest.raises(BackendError, match="changed"):
        service.close_and_archive("test-default+shared")
    assert "test-default" in states


def test_export_failure_keeps_raw_and_reports_partial_result(live, monkeypatch):
    service, name, ref, states = live
    spec = LogSpec(service.config.hub.log_dir, service.config.log_settings)
    directory = new_instance(spec, name)
    write_chunk(directory, b"retain these bytes", spec.settings)
    service.backend.output_tap.active_id.side_effect = [directory.name, directory.name, None]
    monkeypatch.setattr("ssh_hub_manager.session_log.export_text", Mock(side_effect=OSError("disk full")))
    result = service.close_and_archive(ref)
    assert name not in states and result["runtime_closed"]
    assert result["archive_status"] == "failed"
    assert next(directory.glob("*.raw")).read_bytes() == b"retain these bytes"
