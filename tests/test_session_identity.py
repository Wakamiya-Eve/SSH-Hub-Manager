from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

import pytest

from ssh_hub_manager.gateway.session_identity import (
    SessionIdentityError,
    describe_runtime_name,
    parse_gateway_username,
    resolve_session_reference,
    runtime_name_for_session_id,
    validate_runtime_namespaces,
)


def test_gateway_username_creates_high_entropy_identity():
    identity = parse_gateway_username("ssh-hub", "ssh-hub", "n2830-default")
    assert identity.mode == "create"
    assert identity.session_id is not None
    assert len(identity.session_id) == 32
    assert identity.runtime_name == runtime_name_for_session_id(
        "n2830-default", identity.session_id
    )


def test_gateway_username_resumes_exact_identity():
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    identity = parse_gateway_username(
        f"ssh-hub+{session_id}", "ssh-hub", "n2830-default"
    )
    assert identity.mode == "resume"
    assert identity.session_id == session_id
    assert identity.runtime_name == runtime_name_for_session_id(
        "n2830-default", session_id
    )


def test_gateway_username_selects_explicit_shared_identity():
    identity = parse_gateway_username(
        "ssh-hub+shared", "ssh-hub", "n2830-default"
    )
    assert identity.mode == "shared"
    assert identity.session_id is None
    assert identity.runtime_name == "n2830-default"


@pytest.mark.parametrize("username", [
    "other-user",
    "ssh-hub+short",
    "ssh-hub+" + "A" * 32,
    "ssh-hub+../etc/passwd",
    "ssh-hub+shared+extra",
])
def test_gateway_username_rejects_invalid_selectors(username):
    with pytest.raises(SessionIdentityError):
        parse_gateway_username(username, "ssh-hub", "n2830-default")


def test_runtime_names_are_scoped_by_configured_session():
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    assert runtime_name_for_session_id("alpha", session_id) != (
        runtime_name_for_session_id("beta", session_id)
    )
    runtime_name = runtime_name_for_session_id("x" * 64, session_id)
    assert len(runtime_name) == 45
    expected_prefix = hashlib.sha256(b"x" * 64).hexdigest()[:10]
    assert runtime_name.startswith(f"g-{expected_prefix}-")
    default_socket = (
        Path("/home/ssh-hub/.local/state/ssh-hub-manager")
        / "dtach" / f"{runtime_name}.sock"
    )
    assert len(str(default_socket).encode("utf-8")) <= 100


def test_cli_reference_round_trip(configured):
    path, config, _, _ = configured
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    runtime_name = runtime_name_for_session_id("test-default", session_id)
    assert resolve_session_reference(
        config, f"test-default+{session_id}"
    ) == ("test-default", runtime_name)
    assert resolve_session_reference(
        config, "test-default+shared"
    ) == ("test-default", "test-default")
    assert describe_runtime_name(config, runtime_name) == (
        "test-default", f"test-default+{session_id}"
    )


def test_cli_reference_rejects_unknown_or_malformed_id(configured):
    _, config, _, _ = configured
    with pytest.raises(SessionIdentityError):
        resolve_session_reference(config, "test-default+not-a-ticket")
    with pytest.raises(SessionIdentityError):
        resolve_session_reference(config, "missing+shared")


def test_runtime_namespace_collision_is_rejected(configured, monkeypatch):
    _, config, _, _ = configured
    from ssh_hub_manager.gateway import session_identity

    config = replace(
        config,
        sessions={
            "test-default": config.sessions["test-default"],
            "other": replace(config.sessions["test-default"], name="other"),
        },
    )
    monkeypatch.setattr(session_identity, "_runtime_prefix", lambda _name: "g-collision-")
    with pytest.raises(SessionIdentityError, match="namespace collision"):
        validate_runtime_namespaces(config)

def test_configured_session_cannot_use_reserved_dynamic_runtime_name(configured):
    _, config, _, _ = configured
    base = config.sessions["test-default"]
    reserved_name = "g-0123456789-a83f29d17c4e6b908a2d51f3e7c60942"
    config = replace(
        config,
        sessions={reserved_name: replace(base, name=reserved_name)},
    )
    with pytest.raises(SessionIdentityError, match="reserved for dynamic Runtime"):
        validate_runtime_namespaces(config)
