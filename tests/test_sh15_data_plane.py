from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest

from ssh_hub_manager import credentials
from ssh_hub_manager.gateway import channel_gateway
from ssh_hub_manager.gateway import exec as exec_gateway
from ssh_hub_manager.gateway import sftp as sftp_gateway
from ssh_hub_manager.gateway.exec import relay_exec
from ssh_hub_manager.gateway.sftp import relay_sftp
from ssh_hub_manager.models import CredentialProviderConfig


class ProcessReplaced(Exception):
    pass


def _capture_exec(calls):
    def replace(program, argv):
        calls.append((program, list(argv)))
        raise ProcessReplaced
    return replace


def _dynamic_environment(session_id):
    from ssh_hub_manager.gateway.session_identity import runtime_name_for_session_id

    return {
        "SSH_HUB_ALLOWED_USER": "hubuser",
        "SSH_HUB_SESSION_MODE": "create",
        "SSH_HUB_RUNTIME_SESSION": runtime_name_for_session_id(
            "test-default", session_id
        ),
        "SSH_HUB_SESSION_ID": session_id,
    }


def test_sftp_and_exec_ignore_persistent_shell_runtime_identity(configured, monkeypatch):
    _, config, key, _ = configured
    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    environ = _dynamic_environment(session_id)
    agent_scopes = []

    def select_sftp_agent(config_arg, name, current_socket):
        agent_scopes.append(("sftp", name, current_socket))
        return None

    def select_exec_agent(config_arg, name, current_socket):
        agent_scopes.append(("exec", name, current_socket))
        return None

    monkeypatch.setattr(sftp_gateway, "select_agent", select_sftp_agent)
    monkeypatch.setattr(exec_gateway, "select_agent", select_exec_agent)

    sftp_calls = []
    with pytest.raises(ProcessReplaced):
        relay_sftp(
            config,
            "test-default",
            exec_process=_capture_exec(sftp_calls),
            environ=environ,
        )
    sftp_argv = sftp_calls[0][1]
    assert sftp_argv[-3:] == ["-s", "tester@192.0.2.10", "sftp"]
    assert sftp_argv[sftp_argv.index("-i") + 1] == str(key)
    assert environ["SSH_HUB_RUNTIME_SESSION"] not in sftp_argv

    exec_calls = []
    command = "printf '%s\\n' 'exec remains stateless'"
    with pytest.raises(ProcessReplaced):
        relay_exec(
            config,
            "test-default",
            command=command,
            exec_process=_capture_exec(exec_calls),
            environ=environ,
        )
    exec_argv = exec_calls[0][1]
    assert exec_argv[-2:] == ["tester@192.0.2.10", command]
    assert exec_argv[exec_argv.index("-i") + 1] == str(key)
    assert environ["SSH_HUB_RUNTIME_SESSION"] not in exec_argv
    assert agent_scopes == [
        ("sftp", "test-default", None),
        ("exec", "test-default", None),
    ]


def test_dynamic_shell_identity_does_not_change_forwarding_target_or_agent_scope(
    configured, monkeypatch, tmp_path
):
    _, config, _, _ = configured
    public_key = tmp_path / "id_ed25519.pub"
    public_key.write_text("ssh-ed25519 AAAATEST hub-agent\n", encoding="utf-8")
    public_key.chmod(0o644)
    forwarded_provider = CredentialProviderConfig(
        name="forwarded",
        kind="forwarded_agent",
    )
    forwarded_target = replace(
        config.targets["test"],
        credential_provider="forwarded",
        identity_file=public_key,
    )
    config = replace(
        config,
        credential_providers={
            **config.credential_providers,
            "forwarded": forwarded_provider,
        },
        targets={
            **config.targets,
            "test": forwarded_target,
        },
    )

    session_id = "a83f29d17c4e6b908a2d51f3e7c60942"
    server = channel_gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )
    assert server.begin_auth(f"hubuser+{session_id}") is True
    assert server.session_identity is not None
    assert server.session_identity.mode == "resume"

    class FrontendConnection:
        def get_agent_path(self):
            return "/tmp/frontend-agent-for-this-transport.sock"

        def close(self):
            pass

    class TargetConnection:
        def __init__(self):
            self.closed = False
            self.closed_event = asyncio.Event()

        def is_closed(self):
            return self.closed

        def close(self):
            self.closed = True
            self.closed_event.set()

        async def wait_closed(self):
            await self.closed_event.wait()

    target = TargetConnection()
    options_seen = []
    agent_path = "/tmp/frontend-agent-for-this-transport.sock"

    def select_agent(config_arg, name, current_socket):
        options_seen.append((config_arg, name, current_socket))
        return current_socket

    monkeypatch.setattr(channel_gateway, "select_agent", select_agent)
    monkeypatch.setattr(
        credentials, "validate_agent_socket", lambda value: Path(value)
    )

    async def connect(**kwargs):
        assert kwargs["host"] == "192.0.2.10"
        assert kwargs["agent_path"] == agent_path
        assert kwargs["client_keys"] == []
        return target

    monkeypatch.setattr(channel_gateway.asyncssh, "connect", connect)

    async def run():
        server.connection = FrontendConnection()
        assert await server._get_target_connection() is target
        assert options_seen == [(
            config,
            "test-default",
            agent_path,
        )]
        # The forwarding transport remains scoped to the configured Session,
        # never to the dynamic persistent-shell Runtime name.
        assert options_seen[0][1] != server.session_identity.runtime_name
        server.connection_lost(None)
        await asyncio.sleep(0)
        assert target.closed

    asyncio.run(run())


def test_sftp_and_exec_child_channels_never_receive_shell_identity(
    configured, tmp_path
):
    _, config, _, _ = configured
    server = channel_gateway.GatewaySSHServer(
        config, "test-default", "hubuser", tmp_path / "Xauthority"
    )
    server.begin_auth("hubuser+a83f29d17c4e6b908a2d51f3e7c60942")

    class Channel:
        def get_environment(self):
            return {
                "SSH_HUB_SESSION_MODE": "create",
                "SSH_HUB_RUNTIME_SESSION": "client-controlled",
                "SSH_HUB_SESSION_ID": "client-controlled",
            }

        def get_agent_path(self):
            return None

        def get_x11_display(self):
            return None

        def get_extra_info(self, name):
            return None

    session = channel_gateway.GatewaySSHSession(server)
    session.channel = Channel()

    for kind, command in (("sftp", None), ("exec", "uname -a")):
        session.kind = kind
        session.command = command
        env = session._child_environment()
        assert "SSH_HUB_ALLOWED_USER" not in env
        assert "SSH_HUB_SESSION_MODE" not in env
        assert "SSH_HUB_RUNTIME_SESSION" not in env
        assert "SSH_HUB_SESSION_ID" not in env
        if kind == "sftp":
            assert env["SSH_ORIGINAL_COMMAND"] == channel_gateway.SFTP_COMMAND
        else:
            assert env["SSH_ORIGINAL_COMMAND"] == command
