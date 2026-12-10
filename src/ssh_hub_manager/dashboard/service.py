"""Dashboard queries over existing Hub policy and runtime state."""

from pathlib import Path

from ..backends import BackendError, create_backend
from ..config import load_config
from ..gateway.session_identity import describe_runtime_name, session_id_from_runtime_name
from ..models import HubConfig
from .logs import list_archives, read_archive


class DashboardService:
    def __init__(self, config: HubConfig, backend):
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
        ))

    def list_configured_sessions(self) -> list[dict]:
        """Report policy eligibility only. A configured port may have no listener."""
        rows = []
        for session in self.config.sessions.values():
            target = self.config.targets[session.target]
            provider = self.config.credential_providers[target.credential_provider]
            reason = None
            if not target.enabled:
                reason = "target_disabled"
            elif session.backend != "dtach":
                reason = "unsupported_backend"
            elif provider.kind != "hub_local":
                reason = "requires_forwarded_agent"
            rows.append(dict(
                configured_session=session.name, target=session.target,
                listen_port=session.listen_port, logging_enabled=session.logging,
                can_create=reason is None, unavailable_reason=reason,
            ))
        return rows

    def _identity(self, name: str) -> dict:
        configured, ref = describe_runtime_name(self.config, name)
        session = self.config.sessions.get(configured) if configured else None
        shared = configured == name
        return dict(
            runtime_name=name, session_ref=ref if session else None,
            configured_session=configured, target=session.target if session else None,
            mode="shared" if shared else ("dynamic" if session else "unmapped"),
            session_id=None if shared else session_id_from_runtime_name(name),
        )

    def list_sessions(self) -> list[dict]:
        """One snapshot for both views. Liveness refers to the local runtime."""
        rows = []
        for state in self.backend.list_sessions():
            row = self._identity(state.name)
            session = self.config.sessions.get(row["configured_session"])
            row.update(
                runtime_alive=True, attached_clients=state.attached_clients,
                logging_enabled=session.logging if session else None,
                listen_port=session.listen_port if session else None,
            )
            rows.append(row)
        return rows

    def list_logs(self, *, session_id: str | None = None) -> list[dict]:
        """Resolve history from disk even when no runtime or configuration survives."""
        rows = []
        for entry in list_archives(self.config.hub.log_dir):
            identity = self._identity(entry["runtime_name"])
            if session_id is None or identity["session_id"] == session_id:
                rows.append({**entry, **identity})
        return rows

    def read_log(self, log_id: str) -> dict:
        return read_archive(self.config.hub.log_dir, log_id)
