from __future__ import annotations

import subprocess

from ssh_hub_manager.environment import check_environment
from ssh_hub_manager.models import SessionBackendConfig


def _ok_run(command, **kwargs):
    return subprocess.CompletedProcess(command, 0, stdout="tmux 3.3a\n", stderr="OpenSSH_9.6\n")


def test_environment_check_passes_when_linux_dependencies_exist():
    report = check_environment(
        SessionBackendConfig("tmux", "tmux"),
        which=lambda name: f"/usr/bin/{name}",
        run=_ok_run,
        system=lambda: "Linux",
        python_version=(3, 12),
    )
    assert report.ok
    assert {item.name for item in report.checks} == {
        "linux", "python", "asyncssh", "ssh", "ssh-keygen", "session-backend:tmux"
    }


def test_environment_check_fails_when_not_linux():
    report = check_environment(
        which=lambda name: f"/usr/bin/{name}",
        run=_ok_run,
        system=lambda: "Windows",
        python_version=(3, 12),
    )
    assert not report.ok
    assert next(item for item in report.checks if item.name == "linux").available is False


def test_environment_check_reports_missing_tmux():
    report = check_environment(
        which=lambda name: None if name == "tmux" else f"/usr/bin/{name}",
        run=_ok_run,
        system=lambda: "Linux",
        python_version=(3, 12),
    )
    backend_check = next(item for item in report.checks if item.name == "session-backend:tmux")
    assert not backend_check.available
    assert not report.ok


def test_environment_check_requires_python_311():
    report = check_environment(
        which=lambda name: f"/usr/bin/{name}",
        run=_ok_run,
        system=lambda: "Linux",
        python_version=(3, 10),
    )
    assert not report.ok
    assert "3.11+" in next(item for item in report.checks if item.name == "python").detail

def test_environment_check_accepts_supported_dtach_09():
    def run(command, **kwargs):
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "dtach - version 0.9\n", "")
        return subprocess.CompletedProcess(command, 0, stdout="available\n", stderr="")

    report = check_environment(
        SessionBackendConfig("dtach", "dtach"),
        which=lambda name: f"/usr/bin/{name}",
        run=run,
        system=lambda: "Linux",
        python_version=(3, 12),
    )
    assert report.ok
    backend = next(item for item in report.checks if item.name == "session-backend:dtach")
    assert backend.available
    assert "0.9" in backend.detail


def test_environment_check_rejects_unsupported_dtach_version():
    def run(command, **kwargs):
        if command[-1] == "--version":
            return subprocess.CompletedProcess(command, 0, "dtach - version 1.0\n", "")
        return subprocess.CompletedProcess(command, 0, stdout="available\n", stderr="")

    report = check_environment(
        SessionBackendConfig("dtach", "dtach"),
        which=lambda name: f"/usr/bin/{name}",
        run=run,
        system=lambda: "Linux",
        python_version=(3, 12),
    )
    assert not report.ok
    backend = next(item for item in report.checks if item.name == "session-backend:dtach")
    assert not backend.available
    assert "dtach 0.9" in backend.detail
