"""Whitelisted SH17 edits. SSH preflight precedes the locked compare-and-swap."""

from __future__ import annotations

import errno
import ipaddress
import re
import socket
import subprocess
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

import tomlkit

from ..backends import BackendError, SessionBackend
from ..config import ConfigError, parse_config
from ..config_store import Action, CommitResult, Conflict, Mutation, StaleRevision, commit
from ..enrollment_pending import enrollment_locks, pending_records
from ..gateway.manager import unified_running
from ..gateway.session_identity import (
    SessionIdentityError, describe_runtime_name, validate_runtime_namespaces,
)
from ..key_store import KeyStore
from ..models import HubConfig, Session
from ..preflight import preflight_target

if TYPE_CHECKING:
    from .schemas import ProfileFields, ProfilePut, SessionPatch, TargetPatch, TemplateCreate


def _port_free(config: HubConfig, port: int) -> None:
    for host in config.hub.listen_hosts or (config.hub.listen_host,):
        address = ipaddress.ip_address(host)
        if address.is_unspecified or address.is_multicast or "%" in host:
            raise ConfigError("invalid gateway address")
        try:
            with socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET) as sock:
                sock.bind((host, port))
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                raise Conflict("port_busy") from exc
            raise


def _allocate_port(config: HubConfig, requested: int | None) -> int:
    used = {session.listen_port for session in config.sessions.values()}
    candidates = (requested,) if requested is not None else range(2201, 65536)
    for port in candidates:
        if port in used:
            continue
        try:
            _port_free(config, port)
        except Conflict:
            continue
        return port
    raise Conflict("port_busy")


def _require_stopped(config: HubConfig, session: Session) -> None:
    if session.listen_port is None:
        return
    if not unified_running(config):
        _require_inactive_unit(session.name)
    _port_free(config, session.listen_port)


def _require_inactive_unit(name: str) -> None:
    unit = f"ssh-hub-channel-gateway-dtach@{name}.service"
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=ActiveState", "--value", unit],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=4, check=False,
        )
    except subprocess.SubprocessError as exc:
        raise OSError("cannot inspect gateway") from exc
    if result.returncode or not result.stdout.strip():
        raise OSError("cannot inspect gateway")
    if result.stdout.strip() not in {"inactive", "failed"}:
        raise Conflict("gateway_running")


def _profile(doc, name: str, body: ProfileFields) -> None:
    if name == "none" or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
        raise ConfigError("invalid profile name")
    if "init_profiles" not in doc:
        doc["init_profiles"] = tomlkit.table()
    profiles = doc["init_profiles"]
    if name not in profiles:
        profiles[name] = tomlkit.table()
    table = profiles[name]
    if body.cwd is None:
        table.pop("cwd", None)
    else:
        table["cwd"] = body.cwd
    table["commands"] = body.commands
    env = tomlkit.inline_table()
    env.update(body.environment)
    table["environment"] = env


def _live(config, backend) -> set[str]:
    try:
        return {name for row in backend.list_sessions()
                if (name := describe_runtime_name(config, row.name)[0]) is not None}
    except BackendError as exc:
        raise OSError("cannot inspect runtimes") from exc


def _actions(session: Session, enabled: bool, live: set[str]) -> list[Action]:
    port = session.listen_port
    if port is None:
        return []
    if not enabled:
        return [] if session.name in live else [Action(session.name, "disable", port)]
    return [Action(session.name, verb, port) for verb in ("enable", "verify")]


@dataclass(frozen=True)
class Delete:
    table: str


@dataclass(frozen=True)
class Edit:
    name: str
    body: SessionPatch | TargetPatch | ProfilePut | Delete | TemplateCreate
    backend: SessionBackend

    def apply(self, document, config: HubConfig) -> Mutation:
        from .schemas import ProfilePut, SessionPatch, TemplateCreate

        body = self.body
        if isinstance(body, TemplateCreate):
            return self._create(document, config, body)
        if isinstance(body, Delete):
            return self._delete(document, config, body.table)
        if isinstance(body, ProfilePut):
            users = [s.name for s in config.sessions.values() if s.init_profile == self.name]
            if sorted(body.confirm_users) != sorted(users):
                raise Conflict("profile_users_changed")
            _profile(document, self.name, body)
            return Mutation(self.name, created=self.name not in config.init_profiles)
        if isinstance(body, SessionPatch):
            return self._session(document, config, body)
        return self._target(document, config, body)

    def _create(self, doc, config: HubConfig, body: TemplateCreate) -> Mutation:
        if config.session_backend.kind != "dtach" or body.name != self.name:
            raise ConfigError("invalid template")
        if self.name in config.sessions or self.name in config.retired_sessions:
            raise Conflict("name_reserved")
        if body.target != body.target.strip() or body.target not in config.targets:
            raise ConfigError("unknown target")
        if body.init_profile is not None and (
            body.init_profile == "none" or body.init_profile not in config.init_profiles
        ):
            raise ConfigError("unknown profile")
        port = _allocate_port(config, body.listen_port)
        session = Session(**body.model_dump(exclude={"listen_port"}), backend="dtach", listen_port=port)
        live = self._check_namespace(config, session)
        if self.name in live:
            raise Conflict("live_runtime")
        if "sessions" not in doc:
            doc["sessions"] = tomlkit.table()
        doc["sessions"][self.name] = dict(
            target=session.target, enabled=session.enabled, logging=session.logging,
            init_profile=session.init_profile or "none", listen_port=port,
        )
        active = session.enabled and config.targets[session.target].enabled
        actions = tuple(_actions(session, True, live)) if active else ()
        return Mutation(self.name, actions, created=True)

    def _check_namespace(self, config: HubConfig, session: Session) -> set[str]:
        # Include both names during a rename. Never adopt an orphan from a manual edit.
        candidate = replace(config, sessions={**config.sessions, session.name: session})
        try:
            validate_runtime_namespaces(candidate)
        except SessionIdentityError as exc:
            raise Conflict("name_reserved") from exc
        return _live(candidate, self.backend)

    def _retire(self, doc, config: HubConfig, new_name: str | None = None) -> Mutation:
        session = config.sessions[self.name]
        if session.enabled and config.targets[session.target].enabled:
            raise Conflict("disable_first")
        if new_name is not None:
            if new_name in config.sessions or new_name in config.retired_sessions:
                raise Conflict("name_reserved")
            live = self._check_namespace(config, replace(session, name=new_name))
        else:
            live = _live(config, self.backend)
        if self.name in live or new_name in live:
            raise Conflict("live_runtime")
        _require_stopped(config, session)
        if new_name and session.listen_port is not None and not unified_running(config):
            _require_inactive_unit(new_name)
        # Move the original TOML table intact. History always retains the old identity.
        if "retired_sessions" not in doc:
            doc["retired_sessions"] = tomlkit.table()
        doc["retired_sessions"][self.name] = session.target
        previous = doc["sessions"].pop(self.name)
        if new_name:
            doc["sessions"][new_name] = previous
        return Mutation(new_name or self.name, tuple(_actions(session, False, live)))

    def _delete(self, doc, config, table: str) -> Mutation:
        name = self.name
        if table not in {"sessions", "targets", "init_profiles"} or name not in doc.get(table, {}):
            raise LookupError("unknown configuration")
        if table == "sessions":
            return self._retire(doc, config)
        if table == "targets" and name in pending_records(KeyStore()):
            raise Conflict("pending_identity")
        field = "target" if table == "targets" else "init_profile"
        if any(getattr(s, field) == name for s in config.sessions.values()):
            raise Conflict("in_use")
        del doc[table][name]
        return Mutation(name)

    def _session(self, doc, config, body: SessionPatch) -> Mutation:
        session = config.sessions[self.name]
        target = config.targets[session.target]
        table = doc["sessions"][self.name]
        if body.rename_to:
            return self._retire(doc, config, body.rename_to)
        if body.copy_profile:
            new = body.copy_profile.name
            if new in config.init_profiles:
                raise Conflict("profile_exists")
            _profile(doc, new, body.copy_profile)
            table["init_profile"] = new
            return Mutation(self.name)
        actions = []
        if body.listen_port is not None and body.listen_port != session.listen_port:
            if session.enabled and target.enabled:
                raise Conflict("disable_first")
            if self.name in _live(config, self.backend):
                raise Conflict("live_runtime")
            if any(s.listen_port == body.listen_port for s in config.sessions.values()):
                raise Conflict("port_busy")
            _require_stopped(config, session)
            _port_free(config, body.listen_port)
            actions.append(Action(self.name, "verify", body.listen_port))
        if body.enabled is not None and session.enabled != body.enabled:
            if body.listen_port is not None and body.listen_port != session.listen_port:
                raise Conflict("separate_activation")
            if target.enabled:
                actions.extend(_actions(session, body.enabled, _live(config, self.backend)))
        for key, value in body.model_dump(exclude_unset=True).items():
            if key == "init_profile" and value is not None and value not in config.init_profiles:
                raise ConfigError("unknown profile")
            table[key] = "none" if value is None else value
        return Mutation(self.name, tuple(actions))

    def _target(self, doc, config, body: TargetPatch) -> Mutation:
        target = config.targets[self.name]
        store = KeyStore()
        pending = pending_records(store)
        if self.name in pending or body.rename_to in pending:
            raise Conflict("pending_identity")
        sessions = [s for s in config.sessions.values() if s.target == self.name]
        if body.rename_to:
            new = body.rename_to
            if new in config.targets:
                raise Conflict("target_name_taken")
            table = doc["targets"].pop(self.name)
            if target.identity_file and target.identity_file.is_relative_to(store.root / "identities"):
                # Keep the binding in the same atomic TOML transaction as the references.
                # Backups and failed edits never need a compensating key-file write.
                try:
                    store.verify_saved(target)
                except (OSError, ValueError):
                    raise Conflict("identity_unavailable") from None
                original = target.identity_name or self.name
                if new == original:
                    table.pop("identity_name", None)
                else:
                    table["identity_name"] = original
            doc["targets"][new] = table
            for session in sessions:
                doc["sessions"][session.name]["target"] = new
            return Mutation(new)
        actions = []
        if body.enabled is None:
            if target.enabled:
                raise Conflict("disable_first")
            if target.identity_file and target.identity_file.is_relative_to(store.root / "identities"):
                raise Conflict("managed_identity")
            if config.credential_providers[target.credential_provider].kind != "hub_local":
                raise Conflict("agent_endpoint")
            live = _live(config, self.backend)
            if any(s.name in live for s in sessions):
                raise Conflict("live_runtime")
            for session in sessions:
                _require_stopped(config, session)
        elif target.enabled != body.enabled:
            live = _live(config, self.backend)
            for session in sessions:
                if session.enabled:
                    actions.extend(_actions(session, body.enabled, live))
        doc["targets"][self.name].update(body.model_dump(exclude_unset=True))
        return Mutation(self.name, tuple(actions))


def save(path: Path, expected: str, edit: Edit) -> CommitResult:
    from .schemas import TargetPatch

    if isinstance(edit.body, TargetPatch) and edit.body.rename_to:
        store = KeyStore()
        if store.root.exists() and edit.name != edit.body.rename_to:
            with enrollment_locks(store, edit.name, edit.body.rename_to):
                return commit(path, expected, edit)
    if isinstance(edit.body, TargetPatch) and edit.body.enabled:
        # Validate as enabled before passing even a single field to OpenSSH.
        data = path.read_bytes()
        if sha256(data).hexdigest() != expected:
            raise StaleRevision
        try:
            doc = tomlkit.parse(data.decode("utf-8"))
            doc["targets"][edit.name]["enabled"] = True
        except KeyError as exc:
            raise LookupError("unknown target") from exc
        except tomlkit.exceptions.TOMLKitError as exc:
            raise ConfigError("cannot edit TOML") from exc
        candidate = parse_config(doc.as_string().encode("utf-8"), path)
        target = candidate.targets[edit.name]
        if candidate.credential_providers[target.credential_provider].kind == "hub_local":
            store = KeyStore()
            if target.identity_file and target.identity_file.is_relative_to(store.root / "identities"):
                try:
                    store.verify_saved(target)
                except (OSError, ValueError):
                    raise Conflict("preflight_failed") from None
            if preflight_target(target, candidate).status != "connected":
                raise Conflict("preflight_failed")
    return commit(path, expected, edit)
