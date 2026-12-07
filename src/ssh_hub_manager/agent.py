"""Per-session forwarded-agent references; never copy keys or proxy signing."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

from .credentials import CredentialProviderError, validate_agent_socket
from .models import HubConfig

AGENT_REFRESH_COMMAND = "ssh-hub-agent-refresh-v1"


def uses_agent(config: HubConfig, name: str) -> bool:
    session = config.sessions.get(name)
    if session is None:
        return False
    target = config.targets[session.target]
    return config.credential_providers[target.credential_provider].kind == "forwarded_agent"


def _reference(config: HubConfig, name: str, *, create=False) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name) or not uses_agent(config, name):
        raise CredentialProviderError("session is not configured for forwarded_agent")
    directory = config.hub.state_dir / "agents"
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = directory.lstat()
    except OSError as exc:
        raise CredentialProviderError("forwarded agent unavailable: no registered reference") from exc
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise CredentialProviderError("agent reference directory must be private and runtime-owned")
    return directory / (name + ".socket")


def refresh_agent(config: HubConfig, name: str, socket: str | None) -> str:
    if not uses_agent(config, name):
        raise CredentialProviderError("session is not configured for forwarded_agent")
    path = validate_agent_socket(socket)
    ref = _reference(config, name, create=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=ref.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(str(path))
        os.replace(temporary, ref)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return str(path)


def registered_agent(config: HubConfig, name: str) -> str:
    ref = _reference(config, name)
    try:
        fd = os.open(ref, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise CredentialProviderError("agent reference must be private and runtime-owned")
            value = stream.read(4096)
    except (OSError, UnicodeError) as exc:
        raise CredentialProviderError("forwarded agent unavailable: no valid registered reference") from exc
    return str(validate_agent_socket(value))


def select_agent(config: HubConfig, name: str, current: str | None) -> str | None:
    if not uses_agent(config, name):
        return None
    if current:
        # A supplied but broken socket must not silently use another client's.
        return refresh_agent(config, name, current)
    return registered_agent(config, name)


def agent_status(config: HubConfig, name: str) -> tuple[bool, str]:
    if not uses_agent(config, name):
        return False, "session uses hub_local or is not configured"
    try:
        registered_agent(config, name)
    except (CredentialProviderError, OSError) as exc:
        return False, str(exc)
    return True, "forwarded agent available (last registered connection)"
