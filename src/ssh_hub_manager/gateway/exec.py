"""SSH exec data plane: replace the gateway process with downstream OpenSSH.

The original SSH command is passed as one remote command string. It is never
evaluated by a Hub-local shell, and this module does not create or attach a
persistent SessionBackend.
"""

from __future__ import annotations

import os

from ..agent import select_agent
from ..models import HubConfig
from ..transport import SSHTransportError, build_target_command


def relay_exec(
    config: HubConfig,
    name: str,
    *,
    command: str,
    pty: bool = False,
    exec_process=os.execvp,
    environ=None,
) -> int:
    """Forward one client exec request to the configured target."""
    if not isinstance(command, str) or "\x00" in command:
        raise SSHTransportError("exec command must be a string without NUL")
    if type(pty) is not bool:
        raise SSHTransportError("pty must be a boolean")

    # Exec is not a persistent-shell action: do not instantiate or inspect
    # the configured SessionBackend.
    session = config.sessions.get(name)
    if session is None:
        raise SSHTransportError(f"unknown session: {name}")
    if not session.enabled:
        raise SSHTransportError("session is disabled")
    target = config.targets.get(session.target)
    if target is None:
        raise SSHTransportError("session target is unavailable")
    if not target.enabled:
        raise SSHTransportError("session target is disabled")

    env = os.environ if environ is None else environ
    socket = (
        None if env.get("SSH_HUB_AGENT_DISABLED") == "1"
        else select_agent(config, name, env.get("SSH_AUTH_SOCK"))
    )
    argv = build_target_command(
        config, session.target, mode="exec", exec_command=command,
        pty=pty, agent_socket=socket,
        x11_forwarding=env.get("SSH_HUB_X11_FORWARDING") == "1",
    )
    # Inherit sshd's channel descriptors unchanged. No local shell or
    # subprocess pipe is introduced between the two SSH transports.
    exec_process(argv[0], argv)
    raise RuntimeError("Exec forwarding process unexpectedly returned")
