"""Stable identities for persistent SSH gateway shell sessions.

The configured session selects target/profile policy. A Session ID selects one
persistent runtime underneath that configured session.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import uuid
from typing import Literal

from ..models import HubConfig

SessionMode = Literal["create", "resume", "shared"]
SESSION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_RUNTIME_NAME_PATTERN = re.compile(r"^g-([0-9a-f]{12})-([0-9a-f]{32})$")


class SessionIdentityError(ValueError):
    """Invalid or unknown persistent-session identity."""


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    mode: SessionMode
    session_id: str | None
    runtime_name: str


def _runtime_prefix(configured_session: str) -> str:
    digest = hashlib.sha256(configured_session.encode("utf-8")).hexdigest()[:12]
    return f"g-{digest}-"


def runtime_name_for_session_id(configured_session: str, session_id: str) -> str:
    """Return a deterministic, backend-safe runtime name for one identity."""
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        raise SessionIdentityError("Session ID must be 32 lowercase hexadecimal characters")
    return _runtime_prefix(configured_session) + session_id


def parse_gateway_username(
    username: str, allowed_user: str, configured_session: str
) -> SessionIdentity:
    """Resolve the frontend SSH username into CREATE, RESUME, or SHARED."""
    if username == allowed_user:
        session_id = uuid.uuid4().hex
        return SessionIdentity(
            "create",
            session_id,
            runtime_name_for_session_id(configured_session, session_id),
        )

    prefix = allowed_user + "+"
    if not username.startswith(prefix):
        raise SessionIdentityError("unsupported SSH username")

    selector = username[len(prefix):]
    if selector == "shared":
        return SessionIdentity("shared", None, configured_session)
    if not SESSION_ID_PATTERN.fullmatch(selector):
        raise SessionIdentityError("invalid SSH Session ID selector")

    return SessionIdentity(
        "resume",
        selector,
        runtime_name_for_session_id(configured_session, selector),
    )


def resolve_session_reference(
    config: HubConfig, reference: str
) -> tuple[str, str]:
    """Resolve a CLI reference into (configured session, runtime name).

    A bare configured name remains an alias for its shared instance. Dynamic
    instances use <configured-name>+<32-hex-session-id>.
    """
    if reference in config.sessions:
        return reference, reference

    if not isinstance(reference, str) or not reference:
        raise SessionIdentityError("session reference must not be empty")

    configured_name, separator, selector = reference.rpartition("+")
    if separator and configured_name in config.sessions:
        if selector == "shared":
            return configured_name, configured_name
        if not SESSION_ID_PATTERN.fullmatch(selector):
            raise SessionIdentityError("invalid Session ID in session reference")
        return (
            configured_name,
            runtime_name_for_session_id(configured_name, selector),
        )

    match = _RUNTIME_NAME_PATTERN.fullmatch(reference)
    if match:
        for name in config.sessions:
            if _runtime_prefix(name) == f"g-{match.group(1)}-":
                return name, reference

    raise SessionIdentityError(f"unknown session reference: {reference}")


def describe_runtime_name(
    config: HubConfig, runtime_name: str
) -> tuple[str | None, str]:
    """Map a live runtime name back to its configured session and CLI alias."""
    if runtime_name in config.sessions:
        return runtime_name, f"{runtime_name}+shared"

    match = _RUNTIME_NAME_PATTERN.fullmatch(runtime_name)
    if match:
        prefix = f"g-{match.group(1)}-"
        session_id = match.group(2)
        for name in config.sessions:
            if _runtime_prefix(name) == prefix:
                return name, f"{name}+{session_id}"

    return None, runtime_name


def session_reference_for_runtime(config: HubConfig, runtime_name: str) -> str:
    """Return the human-readable CLI reference for a runtime name."""
    return describe_runtime_name(config, runtime_name)[1]
