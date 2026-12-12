import os
import pwd
from dataclasses import replace
from unittest.mock import Mock

import pytest

from ssh_hub_manager.backends import BackendError, SessionState
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id


def test_single_snapshot_includes_detached_and_shared(configured):
    config = configured[1]
    backend = Mock()
    ids = ["a" * 32, "b" * 32]
    names = [runtime_name_for_session_id("test-default", sid) for sid in ids]
    backend.list_sessions.return_value = (
        SessionState(names[0], 0, logging_enabled=True), SessionState(names[1], 1), SessionState("test-default", 2),
    )
    rows = DashboardService(config, backend).list_sessions()
    backend.list_sessions.assert_called_once_with()
    assert len(rows) == 3
    assert [r["attached_clients"] for r in rows if r["attached_clients"]] == [1, 2]
    assert rows[0] == dict(
        runtime_name=names[0], configured_session="test-default", target="test",
        session_ref="test-default+" + ids[0], session_id=ids[0], mode="dynamic",
        attached_clients=0, runtime_alive=True, logging_enabled=True, listen_port=None,
        listen_hosts=("127.0.0.1",), resume_username=pwd.getpwuid(os.geteuid()).pw_name + "+" + ids[0],
    )
    assert rows[2]["mode"] == "shared"
    assert rows[2]["session_ref"] == "test-default+shared"
    assert rows[2]["session_id"] is None


def test_unmapped_runtime_remains_visible_without_action_reference(configured):
    backend = Mock()
    name = runtime_name_for_session_id("removed", "c" * 32)
    backend.list_sessions.return_value = [SessionState(name, 1)]
    service = DashboardService(configured[1], backend)
    row, = service.list_sessions()
    assert row["mode"] == "unmapped" and row["session_id"] == "c" * 32
    assert row["session_ref"] is row["target"] is row["logging_enabled"] is None
    backend.list_sessions.return_value = []
    assert service.list_sessions() == []
    backend.list_sessions.side_effect = BackendError("unavailable")
    with pytest.raises(BackendError):
        service.list_sessions()


def test_load_managed_config_and_report_creation_policy(configured, monkeypatch):
    path = configured[0]
    with pytest.raises(BackendError, match="dtach"):
        DashboardService.from_config(path)
    path.write_text(path.read_text().replace('"tmux"', '"dtach"')
                    .replace("[hub]", "[hub]\nrequire_backend_service = true") + """
listen_port = 2201
[credentials.providers.remote]
type = "forwarded_agent"
[targets.remote]
host = "example.test"
user = "user"
credential_provider = "remote"
[sessions.remote]
target = "remote"
backend = "dtach"
""")
    factory = Mock()
    monkeypatch.setattr("ssh_hub_manager.dashboard.service.create_backend", factory)
    service = DashboardService.from_config(path)
    config = service.config
    factory.assert_called_once_with(config.session_backend, config.hub.state_dir, require_running=True)
    rows = {row["target"]: row for row in service.list_configured_sessions()}
    assert rows["test"] == dict(
        configured_session="test-default", target="test", listen_port=2201,
        logging_enabled=True, can_create=True, unavailable_reason=None,
    )
    assert not rows["remote"]["can_create"]
    assert rows["remote"]["unavailable_reason"] == "requires_forwarded_agent"
    disabled = replace(config.targets["test"], enabled=False)
    config = replace(config, targets={**config.targets, "test": disabled})
    rows = DashboardService(config, factory.return_value).list_configured_sessions()
    assert next(r for r in rows if r["target"] == "test")["unavailable_reason"] == "target_disabled"
