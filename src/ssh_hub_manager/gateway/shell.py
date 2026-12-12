"""Persistent shell routing; independent of SSH server and SFTP lifecycle."""

from __future__ import annotations

import os
import sys
from contextlib import ExitStack
from typing import Mapping

from ..backends import BackendError, create_backend
from ..backends.base import validate_session_name
from ..config import load_config
from ..config_store import config_lock
from ..models import HubConfig, Session
from ..profiles import build_profile_command
from ..transport import build_target_command
from ..session_log import LogSpec
from ..agent import uses_agent, refresh_agent, select_agent
from ..credentials import CredentialProviderError
from .session_identity import SessionIdentityError, runtime_name_for_session_id


class GatewayError(ValueError):
    pass


def resolve_session(config: HubConfig, name: str, *, allow_disabled: bool = False) -> Session:
    session = config.sessions.get(name)
    if session is None:
        raise GatewayError(f"unknown session: {name}")
    if not allow_disabled and not session.enabled:
        raise GatewayError("session is disabled")
    if not allow_disabled and not config.targets[session.target].enabled:
        raise GatewayError("session target is disabled")
    if session.backend != config.session_backend.kind:
        raise GatewayError("session backend does not match configured backend")
    return session


def shell_command(
    config: HubConfig, session: Session, *, agent_socket: str | None = None,
    x11_forwarding: bool = False,
) -> list[str]:
    profile = config.init_profiles[session.init_profile] if session.init_profile else None
    return build_target_command(
        config, session.target, mode="shell",
        shell_command=build_profile_command(profile),
        agent_socket=agent_socket, x11_forwarding=x11_forwarding,
    )


def shell_log_spec(config: HubConfig, session: Session) -> LogSpec | None:
    return LogSpec(config.hub.log_dir, config.log_settings) if session.logging else None


def open_session(
    config: HubConfig,
    name: str,
    *,
    runtime_name: str | None = None,
    session_mode: str = "shared",
    session_id: str | None = None,
    backend_factory=create_backend,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Open a persistent runtime while keeping target policy on the configured name.

    CREATE and SHARED may create a missing runtime. RESUME is strict: it must
    attach to an existing runtime and must never silently replace a lost shell.
    """
    with ExitStack() as guard:
        if config.session_backend.kind == "dtach":
            guard.enter_context(config_lock(config.source_path))
            config = load_config(config.source_path)
        return _open_guarded(config, name, runtime_name, session_mode, session_id,
                             backend_factory, environ, guard)


def _open_guarded(config, name, runtime_name, session_mode, session_id,
                  backend_factory, environ, guard):
    recover = config.session_backend.kind == "dtach" and session_mode in {"resume", "shared"}
    session = resolve_session(config, name, allow_disabled=recover)
    disabled = not session.enabled or not config.targets[session.target].enabled
    runtime_name = session.name if runtime_name is None else runtime_name
    if session_mode not in {"create", "resume", "shared"}:
        raise GatewayError("invalid SSH Hub Session mode")
    if session_mode == "shared" and runtime_name != session.name:
        raise GatewayError("shared Session must use its configured runtime name")
    try:
        validate_session_name(runtime_name)
    except BackendError as exc:
        raise GatewayError(str(exc)) from exc

    if config.hub.require_backend_service:
        backend = backend_factory(config.session_backend, config.hub.state_dir, require_running=True)
    else:
        backend = backend_factory(config.session_backend, config.hub.state_dir)

    if disabled:
        # A disabled template can only recover an authenticated, existing shell.
        # No agent refresh, launch callback or fallback to a new shared instance.
        guard.close()
        return backend.coordinator.attach_existing_session(runtime_name)

    env = os.environ if environ is None else environ
    create_fd = env.get("SSH_HUB_CREATE_FD") if session_mode == "create" else None
    if create_fd is not None and env is os.environ:
        os.environ.pop("SSH_HUB_CREATE_FD", None)
        os.set_inheritable(int(create_fd), False)
    current = env.get("SSH_AUTH_SOCK")
    # Credential and target policy always use the Configured Session name,
    # never the dynamic Runtime name.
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

        argv = shell_command(
            config, session, agent_socket=selected,
            x11_forwarding=env.get("SSH_HUB_X11_FORWARDING") == "1",
        )

        # Only a missing runtime invokes launch, under the existing lifecycle
        # lock. Sibling channels share the file offset and can attach freely,
        # but cannot recreate this ID after the original runtime exits.
        if create_fd is not None and os.read(int(create_fd), 1) != b"1":
            raise GatewayError("persistent session ended; reconnect for a new Session ID")
        return argv

    log = shell_log_spec(config, session)
    if session_mode == "resume":
        guard.close()
        return backend.coordinator.attach_existing_session(runtime_name)

    announce = None
    if session_mode == "create" and session_id is not None:
        allowed_user = env.get("SSH_HUB_ALLOWED_USER")
        if not allowed_user:
            raise GatewayError("gateway did not provide the trusted frontend SSH username")

        def announce() -> None:
            try:
                print(
                    f"[SSH Hub] Assigned Session ID: {session_id}\n"
                    f"[SSH Hub] Save this SSH username in this MobaXterm profile "
                    f"to reconnect: {allowed_user}+{session_id}",
                    file=sys.stderr,
                    flush=True,
                )
            except OSError:
                # A client may disconnect while the Runtime is being prepared.
                # The persistent Runtime remains valid and can still be resumed.
                return

    # CREATE reuses its transport identity for additional shell channels;
    # SHARED preserves the legacy configured runtime. The identity banner is
    # emitted only after the Runtime and SH14 restore source are ready.
    def ready():
        guard.close()  # Do not hold the configuration lock across blocking attach.
        if announce is not None:
            announce()

    return backend.coordinator.open_session(
        runtime_name, launch, log_spec=log, on_ready=ready
    )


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

    mode = env.get("SSH_HUB_SESSION_MODE", "shared")
    runtime_name = env.get("SSH_HUB_RUNTIME_SESSION", name)
    session_id = env.get("SSH_HUB_SESSION_ID")

    if mode in {"create", "resume"}:
        try:
            expected_runtime = runtime_name_for_session_id(name, session_id or "")
        except SessionIdentityError as exc:
            raise GatewayError(str(exc)) from exc
        if runtime_name != expected_runtime:
            raise GatewayError("SSH Hub Session ID does not match its Runtime name")
    elif mode == "shared":
        if runtime_name != name or session_id is not None:
            raise GatewayError("invalid shared Session routing metadata")
    else:
        raise GatewayError("invalid SSH Hub Session mode")

    return open_session(
        config,
        name,
        runtime_name=runtime_name,
        session_mode=mode,
        session_id=session_id,
        backend_factory=backend_factory,
        environ=env,
    )
