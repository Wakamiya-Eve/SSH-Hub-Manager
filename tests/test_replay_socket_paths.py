from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ssh_hub_manager.backends.base import BackendError
from ssh_hub_manager.dtach_output import replay_socket_path


STATE_DIRECTORY = Path("/home/ssh-hub/.local/state/ssh-hub-manager/dtach")


def test_replay_socket_path_preserves_existing_short_runtime_names():
    runtime = SimpleNamespace(directory=STATE_DIRECTORY)

    assert replay_socket_path(runtime, "n2830-default") == (
        STATE_DIRECTORY / "r-n2830-default.sock"
    )


def test_replay_socket_path_shortens_long_dynamic_runtime_names_deterministically():
    runtime = SimpleNamespace(directory=STATE_DIRECTORY)
    first = "g-0123456789-" + "a" * 32
    second = "g-0123456789-" + "b" * 32

    first_path = replay_socket_path(runtime, first)
    second_path = replay_socket_path(runtime, second)

    expected_digest = hashlib.sha256(first.encode("ascii")).hexdigest()[:40]
    assert first_path == STATE_DIRECTORY / f"r~{expected_digest}.sock"
    assert len(os.fsencode(first_path)) <= 100
    assert len(os.fsencode(second_path)) <= 100
    assert first_path != second_path
    assert replay_socket_path(runtime, first) == first_path


def test_replay_socket_path_still_rejects_an_excessively_long_state_directory():
    runtime = SimpleNamespace(directory=Path("/" + "x" * 100))
    dynamic_name = "g-0123456789-" + "a" * 32

    with pytest.raises(BackendError, match="dtach replay socket path too long"):
        replay_socket_path(runtime, dynamic_name)
