import os
from dataclasses import replace
from unittest.mock import Mock

import pytest

from ssh_hub_manager.dashboard import logs
from ssh_hub_manager.dashboard.service import DashboardService
from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id
from ssh_hub_manager.session_log import LogError, LogSpec, new_instance, rotate, write_chunk


@pytest.fixture
def history(configured):
    config = configured[1]
    service = DashboardService(config, Mock())
    spec = LogSpec(config.hub.log_dir, config.log_settings)
    sid = "a" * 32
    runtime = runtime_name_for_session_id("test-default", sid)
    directory = new_instance(spec, runtime)
    write_chunk(directory, b"\x1b[31mhello\x1b[0m\n", spec.settings)
    raw = rotate(directory)
    return service, spec, sid, raw


def test_missing_log_root_stays_absent(configured):
    config = configured[1]
    assert DashboardService(config, Mock()).list_logs() == []
    assert not config.hub.log_dir.exists()


def test_history_survives_close_rotation_and_removed_config(history):
    service, spec, sid, raw = history
    shared = new_instance(spec, "test-default")
    write_chunk(shared, b"shared\n", spec.settings)
    rotate(shared)
    write_chunk(raw.parent, b"still recording", spec.settings)
    (raw.parent / "notes.txt").write_text("unrelated")
    rows = service.list_logs()
    assert len(rows) == 2
    assert rows[0]["mode"] == "shared"
    row = rows[1]
    assert row["session_id"] == sid and row["target"] == "test"
    assert row["session_ref"] == "test-default+" + sid
    assert row["instance_id"] == raw.parent.name
    assert row["filename"] == raw.with_suffix(".txt").name
    assert row["archived_at"].endswith("+00:00")
    assert str(spec.root) not in repr(rows)
    assert service.list_logs(session_id=sid) == [row]
    assert service.list_logs(session_id="b" * 32) == []
    assert service.read_log(row["log_id"]) == dict(
        log_id=row["log_id"], text="hello\n", truncated=False, size_bytes=row["size_bytes"],
    )
    assert raw.read_bytes() == b"\x1b[31mhello\x1b[0m\n"
    assert (raw.parent / "active.raw").read_bytes() == b"still recording"
    service.backend.list_sessions.assert_not_called()
    retired = DashboardService(replace(service.config, sessions={}), service.backend)
    old, = retired.list_logs(session_id=sid)
    assert old["target"] is old["session_ref"] is None
    assert retired.read_log(old["log_id"])["text"] == "hello\n"


def test_preview_utf8_boundary_and_pruned_file(history, monkeypatch):
    service, _, _, raw = history
    row, = service.list_logs()
    path = raw.with_suffix(".txt")
    path.write_text("一二三")
    monkeypatch.setattr(logs, "PREVIEW_BYTES", 5)
    preview = service.read_log(row["log_id"])
    assert preview["text"] == "一" and preview["truncated"] and preview["size_bytes"] == 9
    path.unlink()
    with pytest.raises(FileNotFoundError):
        service.read_log(row["log_id"])
    assert service.list_logs() == []


def test_reject_paths_and_non_archives(history):
    service, _, _, raw = history
    row, = service.list_logs()
    prefix = row["log_id"].rsplit(":", 1)[0] + ":"
    for value in (str(raw), "../" + row["log_id"], prefix + raw.name, prefix + "active.raw",
                  prefix + "../private.txt", prefix + "status", prefix + "notes.txt"):
        with pytest.raises(ValueError):
            service.read_log(value)


@pytest.mark.parametrize("level", ["runtime", "instance", "file"])
def test_recheck_symlinks_after_listing(history, level, tmp_path):
    service, _, _, raw = history
    row, = service.list_logs()
    path = dict(runtime=raw.parent.parent, instance=raw.parent, file=raw.with_suffix(".txt"))[level]
    moved = path.rename(tmp_path / "outside-logs")
    path.symlink_to(moved)
    assert service.list_logs() == []
    with pytest.raises(OSError):
        service.read_log(row["log_id"])


@pytest.mark.parametrize("kind", ["public_file", "public_directory", "hardlink", "fifo"])
def test_unsafe_entry_is_not_listed_or_read(history, kind):
    service, _, _, raw = history
    row, = service.list_logs()
    path = raw.with_suffix(".txt")
    if kind == "public_file":
        path.chmod(0o644)
    elif kind == "public_directory":
        path.parent.chmod(0o755)
    elif kind == "hardlink":
        path.unlink()
        os.link(raw, path)
    else:
        path.unlink()
        os.mkfifo(path, 0o600)
    assert service.list_logs() == []
    with pytest.raises((LogError, OSError)):
        service.read_log(row["log_id"])


def test_multiple_segments_and_instances_keep_distinct_ids(history):
    service, spec, sid, raw = history
    first, = service.list_logs()
    write_chunk(raw.parent, b"second\n", spec.settings)
    rotate(raw.parent)
    another = new_instance(spec, first["runtime_name"])
    write_chunk(another, b"third\n", spec.settings)
    rotate(another)
    rows = service.list_logs(session_id=sid)
    assert [service.read_log(row["log_id"])["text"] for row in rows] == [
        "third\n", "second\n", "hello\n",
    ]
    assert rows[-1] == first
