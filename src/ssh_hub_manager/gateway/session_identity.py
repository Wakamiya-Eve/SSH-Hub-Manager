"""Stable identities for persistent SSH gateway shell sessions.

The configured session selects target/profile policy. A Session ID selects one
persistent runtime underneath that configured session.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import secrets
from typing import Literal

from ..models import HubConfig

SessionMode = Literal["create", "resume", "shared"]
SESSION_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_RUNTIME_NAME_PATTERN = re.compile(r"^g-([0-9a-f]{10})-([0-9a-f]{32})$")


class SessionIdentityError(ValueError):
    """Invalid or unknown persistent-session identity."""


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    mode: SessionMode
    session_id: str | None
    runtime_name: str


def _runtime_prefix(configured_session: str) -> str:
    digest = hashlib.sha256(configured_session.encode("utf-8")).hexdigest()[:10]
    return f"g-{digest}-"


def runtime_name_for_session_id(configured_session: str, session_id: str) -> str:
    """Return a deterministic, backend-safe runtime name for one identity."""
    if not SESSION_ID_PATTERN.fullmatch(session_id):
        raise SessionIdentityError("Session ID must be 32 lowercase hexadecimal characters")
    return _runtime_prefix(configured_session) + session_id


def validate_runtime_namespaces(config: HubConfig) -> None:
    """Reject truncated namespace-hash collisions within one Hub configuration."""
    owners: dict[str, str] = {}
    for configured_session in (*config.sessions, *config.retired_sessions):
        if _RUNTIME_NAME_PATTERN.fullmatch(configured_session):
            raise SessionIdentityError(
                f"configured Session name is reserved for dynamic Runtime names: {configured_session!r}"
            )
        prefix = _runtime_prefix(configured_session)
        previous = owners.get(prefix)
        if previous is not None:
            raise SessionIdentityError(
                "configured Session runtime namespace collision: "
                f"{previous!r} and {configured_session!r}"
            )
        owners[prefix] = configured_session


def parse_gateway_username(
    username: str, allowed_user: str, configured_session: str
) -> SessionIdentity:
    """Resolve the frontend SSH username into CREATE, RESUME, or SHARED."""
    if username == allowed_user:
        # 16 cryptographically random bytes = 128 bits of Session ID entropy.
        session_id = secrets.token_hex(16)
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
    if not isinstance(reference, str) or not reference:
        raise SessionIdentityError("session reference must not be empty")
    validate_runtime_namespaces(config)

    if reference in config.sessions:
        return reference, reference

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
        matches = [
            name for name in config.sessions
            if _runtime_prefix(name) == f"g-{match.group(1)}-"
        ]
        if len(matches) == 1:
            return matches[0], reference
        if len(matches) > 1:
            raise SessionIdentityError("ambiguous Runtime namespace; configured hash collision")

    raise SessionIdentityError(f"unknown session reference: {reference}")


def session_id_from_runtime_name(runtime_name: str) -> str | None:
    """Recover a dynamic ID even if its configured session has been removed."""
    match = _RUNTIME_NAME_PATTERN.fullmatch(runtime_name)
    return match.group(2) if match else None


def describe_runtime_name(
    config: HubConfig, runtime_name: str, *, archive: bool = False
) -> tuple[str | None, str]:
    """Retired names are attribution only, never live or resumable identities."""
    validate_runtime_namespaces(config)
    names = (*config.sessions, *config.retired_sessions) if archive else config.sessions
    if runtime_name in names:
        return runtime_name, f"{runtime_name}+shared"

    match = _RUNTIME_NAME_PATTERN.fullmatch(runtime_name)
    if match:
        prefix = f"g-{match.group(1)}-"
        session_id = match.group(2)
        matches = [name for name in names if _runtime_prefix(name) == prefix]
        if len(matches) == 1:
            name = matches[0]
            return name, f"{name}+{session_id}"
        if len(matches) > 1:
            raise SessionIdentityError("ambiguous Runtime namespace; configured hash collision")

    return None, runtime_name


def session_reference_for_runtime(config: HubConfig, runtime_name: str) -> str:
    """Return the human-readable CLI reference for a runtime name."""
    return describe_runtime_name(config, runtime_name)[1]
