"""Small immutable configuration models used by SH-01."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping


@dataclass(frozen=True, slots=True)
class HubSettings:
    # listen_host remains the compatibility alias for the first address.
    # New configurations should use listen_hosts for one or more explicit IPs.
    listen_host: str
    state_dir: Path
    log_dir: Path
    require_backend_service: bool = False
    listen_hosts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ClientAuthSettings:
    authorized_keys_file: Path


@dataclass(frozen=True, slots=True)
class SessionBackendConfig:
    kind: str
    command: str


@dataclass(frozen=True, slots=True)
class CredentialProviderConfig:
    name: str
    kind: str
    options: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Target:
    name: str
    host: str
    user: str
    port: int = 22
    enabled: bool = True
    credential_provider: str = "hub_local"
    identity_file: Path | None = None
    known_hosts_file: Path | None = None
    strict_host_key_checking: bool = True
    connect_timeout: int = 8
    # The original name in a managed key's immutable enrollment record.
    identity_name: str | None = None

    def same_connection_as(self, other: "Target") -> bool:
        """A rename alone must not replace a listener or invalidate an open transport."""
        return (self.host, self.port, self.user, self.credential_provider,
                self.identity_file, self.known_hosts_file, self.strict_host_key_checking) == (
                    other.host, other.port, other.user, other.credential_provider,
                    other.identity_file, other.known_hosts_file, other.strict_host_key_checking)

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}"


@dataclass(frozen=True, slots=True)
class InitProfile:
    name: str
    cwd: str | None = None
    commands: tuple[str, ...] = ()
    environment: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Session:
    name: str
    target: str
    backend: str
    init_profile: str | None = None
    logging: bool = True
    listen_port: int | None = None
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class LogSettings:
    max_size_mib: int = 50
    rotate_seconds: int = 86400
    retention_days: int = 30


@dataclass(frozen=True, slots=True)
class HubConfig:
    source_path: Path
    hub: HubSettings
    client_auth: ClientAuthSettings
    session_backend: SessionBackendConfig
    known_hosts_file: Path
    strict_host_key_checking: bool
    credential_providers: Mapping[str, CredentialProviderConfig]
    targets: Mapping[str, Target]
    sessions: Mapping[str, Session]
    init_profiles: Mapping[str, InitProfile]
    log_settings: LogSettings = field(default_factory=LogSettings)
    retired_sessions: Mapping[str, str] = field(default_factory=dict)
