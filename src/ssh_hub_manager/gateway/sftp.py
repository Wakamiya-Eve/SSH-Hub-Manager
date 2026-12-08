"""SFTP data plane: hand the SSH channel descriptors directly to OpenSSH.

No Python text streams, PTY, tmux, temporary files, payload logging or shell
evaluation. sshd owns the inbound channel; OpenSSH owns the downstream one.
"""

from __future__ import annotations

import os

from ..models import HubConfig
from ..agent import select_agent
from ..transport import build_target_command
from .shell import resolve_session

# sshd exposes the configured subsystem command in SSH_ORIGINAL_COMMAND
# under ForceCommand. If ForceCommand is ever removed, /bin/false fails closed.
SFTP_COMMAND = "/bin/false ssh-hub-sftp-v1"


def relay_sftp(config: HubConfig, name: str, *, exec_process=os.execvp, environ=None) -> int:
    session = resolve_session(config, name)
    env = os.environ if environ is None else environ
    socket = (
        None if env.get("SSH_HUB_AGENT_DISABLED") == "1"
        else select_agent(config, name, env.get("SSH_AUTH_SOCK"))
    )
    argv = build_target_command(config, session.target, mode="sftp", agent_socket=socket)
    # Replace the forced-command process. Descriptors 0/1/2 are inherited
    # unchanged; EOF, backpressure and exit status belong to OpenSSH/sshd.
    exec_process(argv[0], argv)
    raise RuntimeError("SFTP exec unexpectedly returned")
