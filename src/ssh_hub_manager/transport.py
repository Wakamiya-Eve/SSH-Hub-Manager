"""Shared outbound SSH command construction for preflight, shell, exec and SFTP.

No downstream SSH connection is created here. Agent providers may probe a local socket.
Configuration and provider selection are operator-controlled, not client input.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Literal

from .credentials import (
    CredentialProviderError,
    create_credential_provider,
    validate_openssh_path,
)
from .models import HubConfig

SSHMode = Literal["preflight", "shell", "exec", "sftp"]


class SSHTransportError(ValueError):
    """The configured target cannot safely produce an outbound SSH command."""


def _known_hosts_option(path: Path) -> str:
    value = validate_openssh_path(path, "known_hosts_file")
    try:
        info = path.stat()
    except FileNotFoundError as exc:
        raise SSHTransportError(f"known_hosts file not found: {path}") from exc
    except OSError as exc:
        raise SSHTransportError("cannot inspect known_hosts file") from exc
    if not stat.S_ISREG(info.st_mode) or not os.access(path, os.R_OK):
        raise SSHTransportError("known_hosts must be a readable regular file")
    if info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
        raise SSHTransportError("known_hosts must be owned by root or the Hub runtime user and not group/world writable")
    # -o is parsed as ssh_config syntax even when passed as one argv element.
    return f'UserKnownHostsFile="{value}"'


def build_target_command(
    config: HubConfig,
    target_name: str,
    *,
    mode: SSHMode,
    ssh_executable: str = "ssh",
    timeout: int | None = None,
    shell_command: str | None = None,
    exec_command: str | None = None,
    pty: bool = False,
    agent_socket: str | None = None,
) -> list[str]:
    """Resolve a configured alias and build an argv with one authentication policy.

    shell_command is reserved for the Hub-generated persistent-shell profile.
    exec_command is the original client SSH exec string, passed as one argv
    element to OpenSSH and never evaluated by the Hub. For exec mode, pty
    mirrors whether sshd allocated a PTY on the inbound connection.
    """
    if mode not in {"preflight", "shell", "exec", "sftp"}:
        raise SSHTransportError("unsupported SSH mode")
    if shell_command is not None and (
        mode != "shell" or not isinstance(shell_command, str)
        or not shell_command.strip() or "\x00" in shell_command
    ):
        raise SSHTransportError("shell_command is only valid for shell mode")
    if exec_command is not None and (
        mode != "exec" or not isinstance(exec_command, str) or "\x00" in exec_command
    ):
        raise SSHTransportError("exec_command is only valid for exec mode and must not contain NUL")
    if mode == "exec" and exec_command is None:
        raise SSHTransportError("exec mode requires exec_command")
    if type(pty) is not bool or (mode != "exec" and pty):
        raise SSHTransportError("pty is only valid as a boolean for exec mode")
    try:
        target = config.targets[target_name]
    except KeyError as exc:
        raise SSHTransportError(f"Unknown target '{target_name}'") from exc
    if not target.enabled:
        raise SSHTransportError("target is disabled")
    if not config.strict_host_key_checking or not target.strict_host_key_checking:
        raise SSHTransportError("strict host-key checking is mandatory")
    effective_timeout = target.connect_timeout if timeout is None else timeout
    if type(effective_timeout) is not int or not 1 <= effective_timeout <= 120:
        raise SSHTransportError("connect timeout must be between 1 and 120 seconds")

    try:
        provider_config = config.credential_providers[target.credential_provider]
        provider = create_credential_provider(provider_config.kind, agent_socket=agent_socket)
        auth_options = provider.ssh_options(target)
        known_hosts = _known_hosts_option(target.known_hosts_file or config.known_hosts_file)
    except KeyError as exc:
        raise SSHTransportError("target references an unknown credential provider") from exc
    except CredentialProviderError as exc:
        raise SSHTransportError(str(exc)) from exc

    command = [
        ssh_executable,
        "-F", os.devnull,
        "-tt" if mode == "shell" or (mode == "exec" and pty) else "-T",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={effective_timeout}",
        "-o", "ConnectionAttempts=1",
        "-o", "PreferredAuthentications=publickey",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", known_hosts,
        "-o", f"GlobalKnownHostsFile={os.devnull}",
        "-o", "UpdateHostKeys=no",
        "-o", "ForwardAgent=no",
        "-o", "ClearAllForwardings=yes",
        "-o", "ControlMaster=no",
        "-p", str(target.port),
        *auth_options,
    ]
    if mode != "preflight":
        command.extend(["-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=3"])
    if mode == "sftp":
        command.append("-s")
    command.append(target.destination)
    if mode == "preflight":
        command.append("true")
    elif mode == "sftp":
        command.append("sftp")
    elif mode == "exec":
        command.append(exec_command)
    elif shell_command is not None:
        command.append(shell_command)
    return command
