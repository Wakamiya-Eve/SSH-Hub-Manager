"""Non-interactive outbound SSH connectivity preflight."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable

from .models import HubConfig, Target
from .transport import SSHTransportError, build_target_command


@dataclass(frozen=True, slots=True)
class TargetPreflightResult:
    target: str
    status: str  # connected, failed, skipped
    detail: str
    returncode: int | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"connected", "skipped"}


def preflight_target(
    target: Target,
    config: HubConfig,
    *,
    timeout: int | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> TargetPreflightResult:
    if not target.enabled:
        return TargetPreflightResult(target.name, "skipped", "target is disabled")

    if config.targets.get(target.name) != target:
        return TargetPreflightResult(target.name, "failed", "target does not match the configured definition")
    ssh_executable = which("ssh")

    effective_timeout = target.connect_timeout if timeout is None else timeout
    try:
        command = build_target_command(
            config, target.name, mode="preflight",
            ssh_executable=ssh_executable or "ssh", timeout=effective_timeout,
            agent_socket=os.environ.get("SSH_AUTH_SOCK"),
        )
        if not ssh_executable:
            return TargetPreflightResult(target.name, "failed", "OpenSSH client executable 'ssh' not found")
        completed = run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=effective_timeout + 5,
            check=False,
        )
    except SSHTransportError as exc:
        return TargetPreflightResult(target.name, "failed", str(exc))
    except subprocess.TimeoutExpired:
        return TargetPreflightResult(
            target.name, "failed", f"SSH preflight timed out after {effective_timeout + 5}s"
        )
    except OSError as exc:
        return TargetPreflightResult(target.name, "failed", f"could not execute SSH: {exc}")

    if completed.returncode == 0:
        return TargetPreflightResult(
            target.name, "connected", f"authenticated to {target.destination}:{target.port}; host key accepted", 0
        )
    detail = (completed.stderr or "SSH exited unsuccessfully").strip()
    detail = "".join(ch if ch.isprintable() else " " for ch in detail)
    if len(detail) > 500:
        detail = detail[:497] + "..."
    return TargetPreflightResult(target.name, "failed", detail, completed.returncode)


def preflight_targets(
    config: HubConfig,
    *,
    target_name: str | None = None,
    timeout: int | None = None,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> tuple[TargetPreflightResult, ...]:
    if target_name is not None and target_name not in config.targets:
        raise ValueError(f"Unknown target '{target_name}'")
    selected = (
        [config.targets[target_name]] if target_name is not None else list(config.targets.values())
    )
    return tuple(
        preflight_target(target, config, timeout=timeout, which=which, run=run)
        for target in selected
    )
