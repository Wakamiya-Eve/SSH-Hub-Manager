"""Enrollment policy and SH17 publication. No SSH inside the configuration lock."""

from dataclasses import dataclass, replace
import re

import tomlkit

from .backends import create_backend
from .config import _PLACEHOLDERS, _USER_NAME
from .config_store import Conflict, Mutation, Snapshot, StaleRevision
from .dashboard.edits import _live, _require_stopped
from .gateway import manager
from .key_store import HostPin, Identity, KeyStore, host_token
from .models import HubConfig, Target


@dataclass(frozen=True)
class EnrollmentSpec:
    mode: str
    name: str
    target_kind: str | None = None
    host: str | None = None
    user: str | None = None
    port: int = 22
    connect_timeout: int = 8
    expected_fingerprint: str | None = None
    confirm_repair: bool = False

    def candidate(self, config: HubConfig) -> Target:
        if (self.mode not in ("initialize", "repair", "resume") or
                self.target_kind not in ("existing", "new") or
                self.confirm_repair is not (self.mode == "repair") or
                (self.mode == "repair" and self.target_kind != "existing") or
                not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", self.name) or
                not self.host or not self.user or not _USER_NAME.fullmatch(self.user) or
                self.user.casefold() in _PLACEHOLDERS or
                type(self.connect_timeout) is not int or not 1 <= self.connect_timeout <= 120 or
                not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", self.expected_fingerprint or "")):
            raise ValueError("invalid enrollment")
        host_token(self.host, self.port)
        provider = next((k for k, v in config.credential_providers.items()
                         if v.kind == "hub_local"), None)
        if provider is None:
            raise Conflict("missing local provider")
        return Target(self.name, self.host, self.user, self.port,
                      credential_provider=provider, connect_timeout=self.connect_timeout)

    def check(self, config: HubConfig):
        old = config.targets.get(self.name)
        if (old is None) != (self.target_kind == "new"):
            raise Conflict("target kind changed")
        if any(t.name != self.name and
               (t.host.casefold(), t.port, t.user) == (self.host.casefold(), self.port, self.user)
               for t in config.targets.values()):
            raise Conflict("account already configured")
        if old is None:
            return
        if old.enabled or config.credential_providers[old.credential_provider].kind != "hub_local":
            raise Conflict("disable local target first")
        placeholder = old.host.casefold() in _PLACEHOLDERS or old.user.casefold() in _PLACEHOLDERS
        if not placeholder and old.identity_file is not None and self.mode == "initialize":
            raise Conflict("explicit repair required")
        sessions = [s for s in config.sessions.values() if s.target == self.name]
        if sessions:
            backend = create_backend(config.session_backend, config.hub.state_dir,
                                     require_running=config.hub.require_backend_service)
            live = _live(config, backend)
            if any(s.name in live for s in sessions):
                raise Conflict("live runtime")
            for session in sessions:
                _require_stopped(config, session)


def with_target(config: HubConfig, target: Target) -> HubConfig:
    return replace(config, targets={**config.targets, target.name: target})


@dataclass(frozen=True)
class Publish:
    spec: EnrollmentSpec
    identity: Identity
    pin: HostPin
    store: KeyStore

    def apply(self, document, config: HubConfig) -> Mutation:
        self.spec.check(config)
        target = self.spec.candidate(config)
        if self.store.verify_identity(target, self.pin, self.identity.key.key_id) != self.identity:
            raise Conflict("identity changed")
        new = self.spec.target_kind == "new"
        if "targets" not in document:
            document["targets"] = tomlkit.table()
        targets = document["targets"]
        if new:
            targets[target.name] = tomlkit.table()
        # A repaired key is bound to the current name, even after earlier renames.
        targets[target.name].pop("identity_name", None)
        targets[target.name].update(dict(
            host=target.host, user=target.user, port=target.port, enabled=new,
            credential_provider=target.credential_provider, connect_timeout=target.connect_timeout,
            identity_file=str(self.identity.identity_file), strict_host_key_checking=True,
            known_hosts_file=str(self.identity.known_hosts_file)))
        return Mutation(target.name, created=new)


def apply_gateway(snapshot: Snapshot) -> str:
    try:
        report = manager.query(snapshot.config, apply=snapshot.revision)
        if report["revision"] != snapshot.revision:
            return "unconfirmed"
        return "partial" if any(r["state"] == "failed" for r in report["listeners"]) else "applied"
    except (OSError, ValueError, KeyError, TypeError, StaleRevision):
        return "unconfirmed"
