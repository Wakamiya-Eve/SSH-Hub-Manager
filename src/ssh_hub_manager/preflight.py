"""Non-interactive outbound SSH connectivity preflight."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .credentials import CredentialProviderError, create_credential_provider
from .models import HubConfig, Target


@dataclass(frozen=True, slots=True)
class TargetPreflightResult:
    target: str
    status: str  # connected, failed, skipped
    detail: str
    returncode: int | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"connected", "skipped"}


def _check_local_files(target: Target, known_hosts: Path, strict: bool) -> str | None:
    if target.identity_file is not None:
        key = target.identity_file
        if not key.is_file():
            return f"identity file not found: {key}"
        if not os.access(key, os.R_OK):
            return f"identity file is not readable: {key}"
        try:
            mode = stat.S_IMODE(key.stat().st_mode)
        except OSError as exc:
            return f"cannot inspect identity file permissions: {exc}"
        if mode & 0o077:
            return f"identity file permissions are too open ({mode:o}); use chmod 600"
    if strict:
        if not known_hosts.is_file():
            return f"known_hosts file not found: {known_hosts}"
        if not os.access(known_hosts, os.R_OK):
            return f"known_hosts file is not readable: {known_hosts}"
    return None


def build_ssh_command(
    target: Target,
    *,
    ssh_executable: str,
    known_hosts_file: Path,
    strict_host_key_checking: bool,
    connect_timeout: int,
) -> list[str]:
    """Build a deterministic argv; no shell is involved."""
    command = [
        ssh_executable,
        "-F", os.devnull,
        "-T",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "ConnectionAttempts=1",
        "-o", "PreferredAuthentications=publickey",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-o", f"StrictHostKeyChecking={'yes' if strict_host_key_checking else 'no'}",
        "-o", f"UserKnownHostsFile={known_hosts_file if strict_host_key_checking else os.devnull}",
        "-o", f"GlobalKnownHostsFile={os.devnull}",
        "-p", str(target.port),
    ]
    provider = create_credential_provider("hub_local")
    command.extend(provider.ssh_options(target))
    command.extend([target.destination, "true"])
    return command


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

    provider_config = config.credential_providers[target.credential_provider]
    try:
        create_credential_provider(provider_config.kind)
    except CredentialProviderError as exc:
        return TargetPreflightResult(target.name, "failed", str(exc))

    ssh_executable = which("ssh")
    if not ssh_executable:
        return TargetPreflightResult(target.name, "failed", "OpenSSH client executable 'ssh' not found")

    known_hosts = target.known_hosts_file or config.known_hosts_file
    strict = target.strict_host_key_checking
    local_error = _check_local_files(target, known_hosts, strict)
    if local_error:
        return TargetPreflightResult(target.name, "failed", local_error)

    effective_timeout = timeout or target.connect_timeout
    try:
        command = build_ssh_command(
            target,
            ssh_executable=ssh_executable,
            known_hosts_file=known_hosts,
            strict_host_key_checking=strict,
            connect_timeout=effective_timeout,
        )
        completed = run(
            command,
            capture_output=True,
            text=True,
            timeout=effective_timeout + 5,
            check=False,
        )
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
    detail = (completed.stderr or completed.stdout or "SSH exited unsuccessfully").strip()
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
