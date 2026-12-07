"""Credential providers for outbound OpenSSH connections."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Protocol, Sequence

from .models import Target


class CredentialProviderError(RuntimeError):
    """Raised when a configured credential provider cannot be used."""


class CredentialProvider(Protocol):
    """Return validated SSH authentication options for the selected target."""

    def ssh_options(self, target: Target) -> Sequence[str]: ...


def validate_openssh_path(path: Path, label: str) -> str:
    """Require literal paths; OpenSSH expands percent tokens and environment references."""
    value = str(path)
    if not path.is_absolute() or any(c in value for c in ('%', '\x00', '\r', '\n', '"', '\\')) or '${' in value:
        raise CredentialProviderError(f"{label} must be an absolute literal OpenSSH path")
    return value


class HubLocalKeyProvider:
    """Validate and use only the explicit Hub-local key, never an ambient agent."""

    def ssh_options(self, target: Target) -> Sequence[str]:
        key = target.identity_file
        if key is None:
            raise CredentialProviderError(
                f"hub_local requires an explicit identity_file for target '{target.name}'"
            )
        value = validate_openssh_path(key, "identity_file")
        try:
            info = key.stat()
        except FileNotFoundError as exc:
            raise CredentialProviderError(f"identity file not found: {key}") from exc
        except OSError as exc:
            raise CredentialProviderError("cannot inspect identity file") from exc
        if not stat.S_ISREG(info.st_mode) or not os.access(key, os.R_OK):
            raise CredentialProviderError("identity file must be a readable regular file")
        if info.st_uid != os.geteuid():
            raise CredentialProviderError("identity file must be owned by the Hub runtime user")
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o077:
            raise CredentialProviderError(
                f"identity file permissions are too open ({mode:o}); use chmod 600"
            )
        return (
            "-i", value,
            "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none",
        )


def validate_agent_socket(value: str | None, *, run=subprocess.run) -> Path:
    if not value:
        raise CredentialProviderError("forwarded agent unavailable: no SSH_AUTH_SOCK")
    path = Path(value)
    validate_openssh_path(path, "agent socket")
    try:
        info = path.lstat()
    except OSError as exc:
        raise CredentialProviderError("forwarded agent expired or unavailable") from exc
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise CredentialProviderError("forwarded agent must be a runtime-owned Unix socket")
    # ssh-add is a bounded availability probe, not an authentication guarantee.
    # Never print or retain identity lists.
    try:
        result = run(["ssh-add", "-l"], env={**os.environ, "SSH_AUTH_SOCK": str(path)},
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CredentialProviderError("forwarded agent unavailable: probe failed") from exc
    if result.returncode == 1:
        raise CredentialProviderError("forwarded agent has no identities")
    if result.returncode != 0:
        raise CredentialProviderError("forwarded agent expired or unavailable")
    return path


class ForwardedAgentProvider:
    def __init__(self, socket: str | None):
        self.socket = socket

    def ssh_options(self, target: Target) -> Sequence[str]:
        path = validate_agent_socket(self.socket)
        options = ["-o", f'IdentityAgent="{path}"']
        if target.identity_file is None:
            # Explicitly suppress default identity files; only agent keys.
            return (*options, "-o", "IdentityFile=none", "-o", "IdentitiesOnly=no")
        key = target.identity_file
        value = validate_openssh_path(key, "public identity_file")
        try:
            info = key.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022:
                raise CredentialProviderError("agent identity_file must be a trusted public key file")
            with key.open("rb") as stream:
                prefix = stream.read(4096).split()
            if len(prefix) < 2 or not prefix[0].startswith((b"ssh-", b"ecdsa-", b"sk-")):
                raise CredentialProviderError("agent identity_file must contain an OpenSSH public key, not a private key")
        except OSError as exc:
            raise CredentialProviderError("agent public identity_file unavailable") from exc
        return (*options, "-i", value, "-o", "IdentitiesOnly=yes")


def create_credential_provider(kind: str, *, agent_socket: str | None = None) -> CredentialProvider:
    if kind == "hub_local":
        return HubLocalKeyProvider()
    if kind == "forwarded_agent":
        return ForwardedAgentProvider(agent_socket)
    raise CredentialProviderError(f"Unsupported credential provider: {kind}")
