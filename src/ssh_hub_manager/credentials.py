"""Credential-provider boundary; SH-01 implements Hub-local keys only."""

from __future__ import annotations

from typing import Protocol, Sequence

from .models import Target


class CredentialProviderError(RuntimeError):
    """Raised when a configured credential provider cannot be used."""


class CredentialProvider(Protocol):
    """Interface consumed by outbound SSH operations.

    A future forwarded-agent provider can implement this contract without
    changing target selection, session management, or SSH channel dispatch.
    """

    def ssh_options(self, target: Target) -> Sequence[str]: ...


class HubLocalKeyProvider:
    """Build OpenSSH options for a key stored on the Hub."""

    def ssh_options(self, target: Target) -> Sequence[str]:
        if target.identity_file is None:
            raise CredentialProviderError(
                f"hub_local requires an explicit identity_file for target '{target.name}'"
            )
        return (
            "-i", str(target.identity_file),
            "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none",
        )


def create_credential_provider(kind: str) -> CredentialProvider:
    if kind == "hub_local":
        return HubLocalKeyProvider()
    if kind == "forwarded_agent":
        raise CredentialProviderError(
            "forwarded_agent is reserved for a later milestone and is not implemented in SH-01"
        )
    raise CredentialProviderError(f"Unsupported credential provider: {kind}")
