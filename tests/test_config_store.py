"""Atomic, versioned changes without a running Dashboard or a real SSH connection."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest

from ssh_hub_manager import config_store as store
from ssh_hub_manager.config import ConfigError, load_config
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import SessionIdentityError


@dataclass
class SetEnabled:
    enabled: object

    def apply(self, doc, config):
        doc["sessions"]["test-default"]["enabled"] = self.enabled
        return store.Mutation("test-default")


@pytest.fixture
def path(configured):
    source = configured[0]
    source.write_text("# keep this comment\n" + source.read_text().replace('"tmux"', '"dtach"'))
    source.chmod(0o600)
    return source


def test_legacy_default_backup_and_reload(path, monkeypatch):
    before = store.read(path)
    assert before.config.sessions["test-default"].enabled
    factory = Mock()
    monkeypatch.setattr("ssh_hub_manager.dashboard.service.create_backend", factory)
    service = DashboardService.from_config(path)
    assert service.list_configured_sessions()[0]["can_create"]
    old = path.read_bytes()
    result = store.commit(path, before.revision, SetEnabled(False))
    assert result.snapshot == store.read(path)
    assert result.snapshot.config.source_path == path
    assert result.snapshot.revision != before.revision
    assert old == Path(str(path) + ".bak").read_bytes()
    assert path.read_bytes().startswith(b"# keep this comment")
    for file in (path, Path(str(path) + ".bak"), Path(str(path) + ".lock")):
        assert file.stat().st_mode & 0o777 == 0o600
    assert not load_config(path).sessions["test-default"].enabled
    assert service.list_configured_sessions()[0]["unavailable_reason"] == "session_disabled"
    with pytest.raises(ValueError, match="session_disabled"):
        service.create_session("test-default")
    factory.return_value.coordinator.ensure_session.assert_not_called()
    assert DashboardService.from_config(path).config == result.snapshot.config


def test_same_version_has_one_winner(path):
    expected = store.read(path).revision

    def write(_):
        try:
            store.commit(path, expected, SetEnabled(False))
            return 1
        except store.StaleRevision:
            return 0

    with ThreadPoolExecutor(max_workers=5) as workers:
        assert sum(workers.map(write, range(5))) == 1


def test_bad_candidate_and_reserved_namespace_preserve_source(path):
    old = path.read_bytes()
    revision = store.read(path).revision
    with pytest.raises(ConfigError):
        store.commit(path, revision, SetEnabled("false"))

    class Reserved:
        def apply(self, doc, config):
            doc["sessions"]["g-" + "a" * 10 + "-" + "0" * 32] = {"target": "test"}
            return store.Mutation("invalid")

    with pytest.raises(SessionIdentityError):
        store.commit(path, revision, Reserved())
    assert path.read_bytes() == old
    assert not list(path.parent.glob("." + path.name + ".*"))


@pytest.mark.parametrize("suffix", ["", ".bak", ".lock"])
def test_refuse_link_or_shared_inode(path, suffix, tmp_path):
    revision = store.read(path).revision
    original = path.read_bytes()
    other = tmp_path / "other"
    other.write_bytes(original)
    other.chmod(0o600)
    victim = Path(str(path) + suffix)
    victim.unlink(missing_ok=True)
    victim.symlink_to(other)
    with pytest.raises(OSError):
        store.commit(path, revision, SetEnabled(False))
    victim.unlink()
    victim.hardlink_to(other)
    with pytest.raises(OSError):
        store.commit(path, revision, SetEnabled(False))
    assert other.read_bytes() == original


def test_external_edit_detected_before_replace(path):
    revision = store.read(path).revision

    class ConcurrentEditor:
        def apply(self, doc, config):
            path.write_text("# changed by operator\n" + path.read_text())
            return SetEnabled(False).apply(doc, config)

    with pytest.raises(store.StaleRevision):
        store.commit(path, revision, ConcurrentEditor())
    assert path.read_text().startswith("# changed by operator")


def test_replace_failure_preserves_old_version(path, monkeypatch):
    old = path.read_bytes()
    replace = store.os.replace

    def interrupt(src, dst):
        if dst == path:
            raise OSError("simulated write failure")
        replace(src, dst)

    monkeypatch.setattr(store.os, "replace", interrupt)
    with pytest.raises(OSError):
        store.commit(path, store.read(path).revision, SetEnabled(False))
    assert path.read_bytes() == old
    assert not list(path.parent.glob("." + path.name + ".*"))
