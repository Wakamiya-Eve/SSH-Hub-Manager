from dataclasses import replace
from unittest.mock import Mock

import pytest

from ssh_hub_manager.backends import BackendError, SessionState
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
from ssh_hub_manager.models import InitProfile
from ssh_hub_manager.profiles import build_profile_command
from ssh_hub_manager.session_log import LogSpec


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
