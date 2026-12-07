"""Credential providers for outbound OpenSSH connections."""

from __future__ import annotations

import os
import stat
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


def create_credential_provider(kind: str) -> CredentialProvider:
    if kind == "hub_local":
        return HubLocalKeyProvider()
    if kind == "forwarded_agent":
        raise CredentialProviderError(
            "forwarded_agent is not implemented; reserved for SH-08"
        )
    raise CredentialProviderError(f"Unsupported credential provider: {kind}")
