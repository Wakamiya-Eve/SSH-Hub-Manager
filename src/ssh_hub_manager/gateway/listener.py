"""Render an isolated OpenSSH listener for a configured session.

sshd handles SSH transport, authentication and PTY allocation. The application
only handles a fixed ForceCommand, executed as the configured non-root user.
The operator installs the rendered config as a root-owned file and runs sshd.
"""

from __future__ import annotations

import ipaddress
import re
import sys
from pathlib import Path

from ..models import HubConfig
from .shell import GatewayError, resolve_session
from .sftp import SFTP_COMMAND
from ..agent import uses_agent


def _safe_path(path: Path | str) -> str:
    # Deliberately restrict paths used in sshd configuration / ForceCommand.
    # This avoids sshd token expansions, line injection and shell ambiguity.
    value = str(path)
    if not Path(value).is_absolute() or not re.fullmatch(r"/[A-Za-z0-9_./-]+", value):
        raise GatewayError("listener paths must be absolute and use safe ASCII characters")
    return value


def render_listener_config(config: HubConfig, name: str, *, user: str,
                           host_key: Path, python_executable: str | None = None) -> str:
    session = resolve_session(config, name)
    if session.listen_port is None:
        raise GatewayError("session has no listen_port configured")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", user) or user == "root":
        raise GatewayError("listener requires a named non-root runtime user")
    listen_hosts = config.hub.listen_hosts or (config.hub.listen_host,)
    addresses = []
    for listen_host in listen_hosts:
        try:
            address = ipaddress.ip_address(listen_host)
        except ValueError as exc:
            raise GatewayError(
                f"hub listener address must be an explicit IP address: {listen_host!r}"
            ) from exc
        if '%' in str(address):
            raise GatewayError("scoped IPv6 listener addresses are not supported")
        if address.is_unspecified or address.is_multicast:
            raise GatewayError("listener must bind specific unicast or loopback IP addresses")
        addresses.append(address)
    if not 1024 <= session.listen_port <= 65535:
        raise GatewayError("listener port must be between 1024 and 65535")
    key = _safe_path(host_key)
    auth = _safe_path(config.client_auth.authorized_keys_file)
    python = _safe_path(python_executable or sys.executable)
    config_path = _safe_path(config.source_path)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
        raise GatewayError("invalid session name")
    agent_enabled = uses_agent(config, name)
    force = f"{python} -m ssh_hub_manager --config {config_path} gateway-dispatch {name}"
    return "\n".join([
        "# SSH Hub Manager: dedicated listener; install as a root-owned config.",
        f"Port {session.listen_port}",
        *[f"ListenAddress {address}" for address in addresses],
        f"HostKey {key}",
        "PidFile none",
        "PermitRootLogin no",
        f"AllowUsers {user}",
        "PubkeyAuthentication yes",
        "AuthenticationMethods publickey",
        f"AuthorizedKeysFile {auth}",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "StrictModes yes",
        "PermitTTY yes",
        f"DisableForwarding {'no' if agent_enabled else 'yes'}",
        f"AllowAgentForwarding {'yes' if agent_enabled else 'no'}",
        "AllowStreamLocalForwarding no",
        "PermitOpen none",
        "PermitListen none",
        "AllowTcpForwarding no",
        "X11Forwarding no",
        "PermitTunnel no",
        "PermitUserRC no",
        "PermitUserEnvironment no",
        "PrintMotd no",
        "PrintLastLog no",
        "UsePAM no",
        f"ForceCommand {force}",
        f"Subsystem sftp {SFTP_COMMAND}",
        "",
    ])
