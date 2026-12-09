from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize(
    "source",
    [
        (
            "from ssh_hub_manager.session_coordinator import SessionCoordinator\n"
            "from ssh_hub_manager.backends import TmuxBackend, DtachBackend\n"
        ),
        (
            "from ssh_hub_manager.backends import TmuxBackend, DtachBackend\n"
            "from ssh_hub_manager.session_coordinator import SessionCoordinator\n"
        ),
    ],
)
def test_backend_facades_and_coordinator_import_in_either_order(source):
    source_root = Path(__file__).resolve().parents[1] / "src"
    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(source_root)
        if not existing
        else str(source_root) + os.pathsep + existing
    )
    result = subprocess.run(
        [sys.executable, "-c", source],
        capture_output=True,
        text=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert result.returncode == 0, result.stderr
