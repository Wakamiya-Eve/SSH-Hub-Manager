"""Fixed SSH gateway request dispatch."""

from __future__ import annotations

import os
import sys
from typing import Mapping

from ..models import HubConfig
from .shell import GatewayError, dispatch_shell
from .sftp import SFTP_COMMAND, relay_sftp


def dispatch_request(config: HubConfig, name: str, *,
                     environ: Mapping[str, str] | None = None,
                     is_terminal: bool | None = None,
                     shell_handler=dispatch_shell, sftp_handler=relay_sftp) -> int:
    env = os.environ if environ is None else environ
    terminal = (sys.stdin.isatty() or sys.stdout.isatty()) if is_terminal is None else is_terminal
    original = env.get("SSH_ORIGINAL_COMMAND")
    if original == SFTP_COMMAND:
        if terminal or env.get("SSH_TTY"):
            raise GatewayError("SFTP requires a non-PTY channel")
        return sftp_handler(config, name)
    if "SSH_ORIGINAL_COMMAND" in env:
        raise GatewayError("unsupported SSH exec/subsystem request")
    # dispatch_shell independently requires both descriptors to be terminals.
    return shell_handler(config, name, environ=env, is_terminal=is_terminal)
