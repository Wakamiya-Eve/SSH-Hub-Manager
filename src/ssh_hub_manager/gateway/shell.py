"""Persistent shell routing; independent of SSH server and SFTP lifecycle."""

from __future__ import annotations

import os
import sys
from typing import Mapping

from ..backends import BackendError, create_backend
from ..models import HubConfig, Session
from ..profiles import build_profile_command
from ..transport import build_target_command
from ..session_log import LogSpec
from ..agent import uses_agent, refresh_agent, select_agent
from ..credentials import CredentialProviderError


class GatewayError(ValueError):
    pass


def resolve_session(config: HubConfig, name: str) -> Session:
    session = config.sessions.get(name)
    if session is None:
        raise GatewayError(f"unknown session: {name}")
    if not config.targets[session.target].enabled:
        raise GatewayError("session target is disabled")
    if session.backend != config.session_backend.kind:
        raise GatewayError("session backend does not match configured backend")
    return session


def open_session(config: HubConfig, name: str, *, backend_factory=create_backend,
                 environ: Mapping[str, str] | None = None) -> int:
    session = resolve_session(config, name)
    if config.hub.require_backend_service:
        backend = backend_factory(config.session_backend, config.hub.state_dir, require_running=True)
    else:
        backend = backend_factory(config.session_backend, config.hub.state_dir)

    env = os.environ if environ is None else environ
    current = env.get("SSH_AUTH_SOCK")
    # Refresh even on attach, but a failed/missing agent cannot invalidate an
    # already authenticated shell. New connections fail closed in launch().
    socket = None
    refresh_error = None
    agent_disabled = env.get("SSH_HUB_AGENT_DISABLED") == "1"
    if current and uses_agent(config, name) and not agent_disabled:
        try:
            socket = refresh_agent(config, name, current)
        except (CredentialProviderError, OSError) as exc:
            refresh_error = exc
            print(f"[WARN] agent refresh: {exc}", file=sys.stderr)

    def launch() -> list[str]:
        if refresh_error is not None:
            raise GatewayError(str(refresh_error))
        if agent_disabled and uses_agent(config, name):
            raise GatewayError("forwarded agent use is disabled by frontend key restrictions")
        selected = None if agent_disabled else (socket or select_agent(config, name, current))

        profile = config.init_profiles[session.init_profile] if session.init_profile else None
        return build_target_command(
            config, session.target, mode="shell",
            shell_command=build_profile_command(profile),
            agent_socket=selected,
            x11_forwarding=env.get("SSH_HUB_X11_FORWARDING") == "1",
        )

    log = LogSpec(config.hub.log_dir, config.log_settings) if session.logging else None
    # The coordinator owns creation, recorder readiness and attach ordering.
    # It never rebuilds a session that already exists.
    return backend.coordinator.open_session(session.name, launch, log_spec=log)


def dispatch_shell(config: HubConfig, name: str, *,
                   environ: Mapping[str, str] | None = None,
                   is_terminal: bool | None = None,
                   backend_factory=create_backend) -> int:
    """Entrypoint for a fixed SSH gateway dispatcher.

    Only permits a real interactive shell/PTY request. The outer dispatcher
    handles SFTP separately; arbitrary exec is never executed locally.
    """
    env = os.environ if environ is None else environ
    terminal = (sys.stdin.isatty() and sys.stdout.isatty()) if is_terminal is None else is_terminal
    if "SSH_ORIGINAL_COMMAND" in env:
        raise GatewayError("SSH exec/subsystem requests are not supported by the shell handler")
    if not env.get("SSH_TTY") or not terminal:
        raise GatewayError("an SSH PTY is required for a persistent shell")
    return open_session(config, name, backend_factory=backend_factory, environ=env)
