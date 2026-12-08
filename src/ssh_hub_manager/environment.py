"""Linux and executable dependency checks."""

from __future__ import annotations

import importlib.metadata
import importlib.util
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import Callable

from .models import SessionBackendConfig


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    name: str
    available: bool
    required: bool
    detail: str


@dataclass(frozen=True, slots=True)
class EnvironmentReport:
    platform_name: str
    checks: tuple[DependencyCheck, ...]

    @property
    def ok(self) -> bool:
        return all(check.available or not check.required for check in self.checks)


def check_environment(
    backend: SessionBackendConfig | None = None,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    system: Callable[[], str] = platform.system,
    python_version: tuple[int, int] | None = None,
) -> EnvironmentReport:
    """Check runtime requirements without installing or modifying anything."""
    backend = backend or SessionBackendConfig(kind="tmux", command="tmux")
    platform_name = system()
    version = python_version or (sys.version_info.major, sys.version_info.minor)
    try:
        asyncssh_spec = importlib.util.find_spec("asyncssh")
        if asyncssh_spec is None:
            raise ModuleNotFoundError("asyncssh")
        asyncssh_version = importlib.metadata.version("asyncssh")
        asyncssh_available = True
        asyncssh_detail = f"AsyncSSH {asyncssh_version}"
    except (ModuleNotFoundError, importlib.metadata.PackageNotFoundError, ValueError):
        asyncssh_available = False
        asyncssh_detail = "AsyncSSH is required for the native SSH channel gateway"

    checks: list[DependencyCheck] = [
        DependencyCheck(
            name="linux",
            available=platform_name == "Linux",
            required=True,
            detail=f"detected {platform_name}; Linux is required",
        ),
        DependencyCheck(
            name="python",
            available=version >= (3, 11),
            required=True,
            detail=f"detected Python {version[0]}.{version[1]}; Python 3.11+ is required",
        ),
    ]

    for name, args in (("ssh", ("-V",)), ("ssh-keygen", ("-?",))):
        executable = which(name)
        if not executable:
            checks.append(DependencyCheck(name, False, True, "executable not found in PATH"))
            continue
        try:
            completed = run(
                [executable, *args], capture_output=True, text=True, timeout=5, check=False
            )
            detail = (completed.stderr or completed.stdout or "available").strip().splitlines()[0]
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append(DependencyCheck(name, False, True, f"could not execute: {exc}"))
            continue
        checks.append(DependencyCheck(name, True, True, detail[:240]))

    checks.append(
        DependencyCheck(
            name="asyncssh",
            available=asyncssh_available,
            required=True,
            detail=asyncssh_detail,
        )
    )

    backend_executable = which(backend.command)
    if not backend_executable:
        checks.append(
            DependencyCheck(
                name=f"session-backend:{backend.kind}",
                available=False,
                required=True,
                detail=f"configured executable '{backend.command}' not found in PATH",
            )
        )
    else:
        try:
            version_args = ("--version",) if backend.kind == "dtach" else ("-V",)
            completed = run(
                [backend_executable, *version_args],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            detail = (completed.stdout or completed.stderr or "available").strip().splitlines()[0]
            supported = completed.returncode == 0
            if backend.kind == "dtach":
                supported = supported and "dtach - version 0.9" in detail
            if not supported:
                requirement = (
                    "dtach 0.9 is required for the supported PTY output observer protocol"
                    if backend.kind == "dtach"
                    else "configured session backend version check failed"
                )
                checks.append(
                    DependencyCheck(
                        name=f"session-backend:{backend.kind}",
                        available=False,
                        required=True,
                        detail=requirement,
                    )
                )
            else:
                checks.append(
                    DependencyCheck(
                        name=f"session-backend:{backend.kind}",
                        available=True,
                        required=True,
                        detail=detail[:240],
                    )
                )
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append(
                DependencyCheck(
                    name=f"session-backend:{backend.kind}",
                    available=False,
                    required=True,
                    detail=f"could not execute: {exc}",
                )
            )

    return EnvironmentReport(platform_name=platform_name, checks=tuple(checks))
