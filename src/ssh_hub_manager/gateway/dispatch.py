"""Fixed SSH gateway request dispatch."""

from __future__ import annotations

import os
import sys
from typing import Mapping

from ..models import HubConfig
from .shell import GatewayError, dispatch_shell, resolve_session
from ..agent import AGENT_REFRESH_COMMAND, refresh_agent, uses_agent
from .sftp import SFTP_COMMAND, relay_sftp
from .exec import relay_exec


def dispatch_request(config: HubConfig, name: str, *,
                     environ: Mapping[str, str] | None = None,
                     is_terminal: bool | None = None,
                     shell_handler=dispatch_shell, sftp_handler=relay_sftp,
                     exec_handler=relay_exec, hold=None) -> int:
    env = os.environ if environ is None else environ
    terminal = (sys.stdin.isatty() or sys.stdout.isatty()) if is_terminal is None else is_terminal
    original = env.get("SSH_ORIGINAL_COMMAND")
    if original == AGENT_REFRESH_COMMAND:
        if terminal or env.get("SSH_TTY"):
            raise GatewayError("agent refresh requires a non-PTY channel")
        resolve_session(config, name)
        if not uses_agent(config, name):
            raise GatewayError("agent refresh requires forwarded_agent mode")
        refresh_agent(config, name, env.get("SSH_AUTH_SOCK"))
        print("[OK] agent registered; keep this connection open", flush=True)
        # This dedicated channel intentionally stays alive until stdin EOF.
        # Do not interpret input as commands or forward it to a target.
        if hold is not None:
            hold()
        else:
            while sys.stdin.buffer.read(4096):
                pass
        return 0
    if original == SFTP_COMMAND:
        if terminal or env.get("SSH_TTY"):
            raise GatewayError("SFTP requires a non-PTY channel")
        return sftp_handler(config, name, environ=env)
    if "SSH_ORIGINAL_COMMAND" in env:
        # sshd sets SSH_TTY only when the inbound client requested a PTY.
        return exec_handler(
            config, name, command=original, pty=bool(env.get("SSH_TTY")), environ=env
        )
    # dispatch_shell independently requires both descriptors to be terminals.
    return shell_handler(config, name, environ=env, is_terminal=is_terminal)
