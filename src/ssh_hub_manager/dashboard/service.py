"""Dashboard management over existing Hub policy and runtime state."""

import os
import pwd
import secrets
import time
from pathlib import Path
from contextlib import nullcontext
from functools import wraps

from ..backends import BackendError, SessionState, create_backend
from ..config import ConfigError, load_config
from ..config_store import Snapshot, config_lock, read
from ..gateway.session_identity import (
    describe_runtime_name, resolve_session_reference, runtime_name_for_session_id,
    session_id_from_runtime_name, validate_runtime_namespaces,
)
from ..gateway.shell import shell_command, shell_log_spec
from ..models import HubConfig, Session
from ..session_log import LogError, LogSpec, finalize_instance
from .logs import list_archives, read_archive


def _creation_blocker(config: HubConfig, session: Session) -> str | None:
    target = config.targets[session.target]
    if not session.enabled:
        return "session_disabled"
    if not target.enabled:
        return "target_disabled"
    if session.backend != "dtach" or config.session_backend.kind != "dtach":
        return "unsupported_backend"
    if config.credential_providers[target.credential_provider].kind != "hub_local":
        return "requires_forwarded_agent"
    return None


class ConfigurationView:
    """Project only public fields from one TOML revision per request."""

    def __init__(self, snapshot: Snapshot):
        self.config = snapshot.config
        self.revision = snapshot.revision

    @staticmethod
    def _session(session: Session) -> dict:
        return dict(name=session.name, target=session.target, enabled=session.enabled,
                    backend=session.backend, listen_port=session.listen_port,
                    logging=session.logging, init_profile=session.init_profile)

    def sessions(self) -> list[dict]:
        rows = []
        for session in self.config.sessions.values():
            reason = _creation_blocker(self.config, session)
            rows.append(dict(**self._session(session),
                             target_enabled=self.config.targets[session.target].enabled,
                             can_create=reason is None, unavailable_reason=reason))
        return rows

    def target(self, name: str) -> dict:
        target = self.config.targets[name]
        provider = self.config.credential_providers[target.credential_provider]
        return dict(
            name=name, enabled=target.enabled, host=target.host, port=target.port,
            user=target.user, connect_timeout=target.connect_timeout,
            credential_provider=provider.name, provider_kind=provider.kind,
            has_identity=target.identity_file is not None,
            known_hosts_source="target" if target.known_hosts_file else "global",
            strict_host_key_checking=target.strict_host_key_checking,
            used_by=[s.name for s in self.config.sessions.values() if s.target == name],
        )

    def profile(self, name: str) -> dict:
        profile = self.config.init_profiles[name]
        return dict(name=name, cwd=profile.cwd, environment=dict(profile.environment),
                    commands=list(profile.commands),
                    used_by=[s.name for s in self.config.sessions.values() if s.init_profile == name])

    def detail(self, name: str) -> dict:
        session = self.config.sessions[name]
        reason = _creation_blocker(self.config, session)
        hub = self.config.hub
        return dict(
            session=self._session(session), target=self.target(session.target),
            profile=self.profile(session.init_profile) if session.init_profile else None,
            listen_hosts=hub.listen_hosts or (hub.listen_host,),
            can_create=reason is None, unavailable_reason=reason,
        )


def _current(*, creating=False):
    """Give each operation its own immutable view, even during concurrent commits."""
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            if self.path is None:
                return method(self, *args, **kwargs)
            guard = config_lock(self.path) if creating else nullcontext()
            with guard:
                snapshot = self.snapshot()
                return method(DashboardService(snapshot.config, self.backend), *args, **kwargs)
        return call
    return decorate


class DashboardService:
    def __init__(self, config: HubConfig, backend, *, path: Path | None = None):
        self.path = path
        self.config = config
        self.backend = backend

    @classmethod
    def from_config(cls, path: Path) -> "DashboardService":
        config = load_config(path)
        if config.session_backend.kind != "dtach":
            raise BackendError("dashboard requires the dtach backend")
        return cls(config, create_backend(
            config.session_backend, config.hub.state_dir,
            require_running=config.hub.require_backend_service,
        ), path=path.expanduser().absolute())

    def configurations(self) -> ConfigurationView:
        """Read the configured file only. No backend or target probes."""
        return ConfigurationView(self.snapshot())

    def snapshot(self) -> Snapshot:
        try:
            snapshot = read(self.path or self.config.source_path)
            if self.path is not None and (snapshot.config.hub != self.config.hub or
                                          snapshot.config.session_backend != self.config.session_backend):
                raise OSError("backend settings changed, restart required")
            return snapshot
        except (ConfigError, OSError, RuntimeError) as exc:
            raise OSError("configuration unavailable") from exc

    @_current()
    def list_configured_sessions(self) -> list[dict]:
        """Report policy eligibility only. A configured port may have no listener."""
        rows = []
        for session in self.config.sessions.values():
            reason = _creation_blocker(self.config, session)
            rows.append(dict(
                configured_session=session.name, target=session.target,
                listen_port=session.listen_port, logging_enabled=session.logging,
                can_create=reason is None, unavailable_reason=reason,
            ))
        return rows

    def _identity(self, name: str, *, archive: bool = False) -> dict:
        configured, ref = describe_runtime_name(self.config, name, archive=archive)
        session = self.config.sessions.get(configured)
        target = session.target if session else self.config.retired_sessions.get(configured)
        shared = configured == name
        return dict(
            runtime_name=name, session_ref=ref if configured else None,
            configured_session=configured, target=target,
            mode="shared" if shared else ("dynamic" if configured else "unmapped"),
            session_id=None if shared else session_id_from_runtime_name(name),
        )

    def _live_row(self, state: SessionState) -> dict:
        row = self._identity(state.name)
        session = self.config.sessions.get(row["configured_session"])
        username = None
        if session:
            account = pwd.getpwuid(os.geteuid()).pw_name
            username = f"{account}+{row['session_id'] or 'shared'}"
        logging = state.logging_enabled
        if logging is None and session is not None:
            # Legacy runtimes predate the policy field. Inspect the actual observer.
            tap = self.backend.output_tap.active_id(state.name)
            if isinstance(tap, str):
                logging = not tap.startswith("replay-")
        row.update(
            runtime_alive=True, attached_clients=state.attached_clients,
            logging_enabled=logging,
            listen_port=session.listen_port if session else None,
            listen_hosts=self.config.hub.listen_hosts or (self.config.hub.listen_host,),
            resume_username=username,
        )
        return row

    @_current()
    def list_sessions(self) -> list[dict]:
        """One snapshot for both views. Liveness refers to the local runtime."""
        return [self._live_row(state) for state in self.backend.list_sessions()]

    @_current(creating=True)
    def create_session(self, configured_session: str) -> dict:
        """Start a fresh dynamic shell without attaching the management process."""
        session = self.config.sessions.get(configured_session)
        if session is None:
            raise ValueError("unknown configured session")
        reason = _creation_blocker(self.config, session)
        if reason:
            raise ValueError(reason)
        validate_runtime_namespaces(self.config)
        name = runtime_name_for_session_id(session.name, secrets.token_hex(16))
        created = self.backend.coordinator.ensure_session(
            name, lambda: shell_command(self.config, session),
            log_spec=shell_log_spec(self.config, session),
        )
        if not created:
            raise BackendError("generated runtime already exists")
        state = self.backend.health(name)
        if state is None:
            raise BackendError("runtime exited during startup")
        return self._live_row(state)

    def _live_reference(self, ref: str) -> tuple[SessionState, str]:
        _, name = resolve_session_reference(self.config, ref)
        # Only accept an explicit dashboard row reference, never a bare
        # template (the CLI treats that as an implicit shared instance).
        if describe_runtime_name(self.config, name)[1] != ref:
            raise ValueError("expected an explicit session reference")
        state = self.backend.health(name)
        if state is None:
            raise LookupError("runtime is no longer running")
        return state, name

    @_current()
    def detach_session(self, ref: str) -> dict:
        _, name = self._live_reference(ref)
        self.backend.detach(name)
        state = self.backend.health(name)
        if state is None:
            raise BackendError("runtime exited during detach")
        return self._live_row(state)

    @_current()
    def close_and_archive(self, ref: str, *, timeout: float = 5.0) -> dict:
        """Stop the runtime first. Report transcript failures separately."""
        state, name = self._live_reference(ref)
        tap = self.backend.output_tap
        logging = state.logging_enabled
        instance = tap.active_id(name)

        def check_instance() -> None:
            # Run inside the existing lifecycle lock. A shared name can be
            # reused while this request waits for a concurrent create/close.
            if self.backend.health(name) is None or tap.active_id(name) != instance:
                raise BackendError("runtime changed before close; refresh the session list")

        self.backend.terminate(name, before_stop=check_instance)
        if self.backend.health(name) is not None:
            raise BackendError("runtime still present after termination")

        result = dict(session_ref=ref, runtime_closed=True, archive_status="failed",
                      archived_txt_count=None)
        try:
            deadline = time.monotonic() + timeout
            while instance and tap.active_id(name) == instance:
                if time.monotonic() >= deadline:
                    return {**result, "archive_status": "pending"}
                time.sleep(0.05)
            if not instance or instance.startswith("replay-"):
                if logging is False or (logging is None and instance and instance.startswith("replay-")):
                    result.update(archive_status="disabled", archived_txt_count=0)
                return result
            spec = LogSpec(self.config.hub.log_dir, self.config.log_settings)
            clean, count = finalize_instance(spec, name, instance)
            result.update(archive_status="complete" if clean else "incomplete",
                          archived_txt_count=count)
        except (BackendError, LogError, OSError, ValueError):
            # The runtime is already gone. Never retry termination or claim a
            # clean capture just because an older TXT exists for this name.
            return result
        return result

    @_current()
    def list_logs(self, *, session_id: str | None = None) -> list[dict]:
        """Resolve history from disk even when no runtime or configuration survives."""
        rows = []
        for entry in list_archives(self.config.hub.log_dir):
            identity = self._identity(entry["runtime_name"], archive=True)
            if session_id is None or identity["session_id"] == session_id:
                rows.append({**entry, **identity})
        return rows

    @_current()
    def read_log(self, log_id: str) -> dict:
        return read_archive(self.config.hub.log_dir, log_id)
