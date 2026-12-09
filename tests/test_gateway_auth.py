from __future__ import annotations

import asyncio

import asyncssh
import pytest

from ssh_hub_manager.gateway.channel_gateway import GatewaySSHServer, GatewaySSHSession


def test_asyncssh_public_key_auth_accepts_session_selectors(configured, tmp_path, monkeypatch):
    _, config, _, _ = configured
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    authorized_keys = tmp_path / "authorized_keys"
    authorized_keys.write_bytes(client_key.export_public_key())
    authorized_keys.chmod(0o600)

    servers = []

    def server_factory():
        server = GatewaySSHServer(
            config, "test-default", "hubuser", tmp_path / "Xauthority"
        )
        servers.append(server)
        return server

    async def run():
        listener = await asyncssh.listen(
            "127.0.0.1",
            0,
            server_factory=server_factory,
            server_host_keys=[host_key],
            authorized_client_keys=str(authorized_keys),
            public_key_auth=True,
            password_auth=False,
            kbdint_auth=False,
            allow_pty=True,
            encoding=None,
        )
        port = listener.get_port()

        async def connect(username):
            return await asyncssh.connect(
                "127.0.0.1",
                port=port,
                username=username,
                client_keys=[client_key],
                known_hosts=None,
                preferred_auth=["publickey"],
                password_auth=False,
            )

        try:
            first_connection = await connect("hubuser")
            first_server = servers[-1]
            first_identity = first_server.session_identity
            assert first_identity.mode == "create"
            assert len(first_identity.session_id) == 32

            # Open two actual SSH shell channels on the same transport.
            # The test replaces only the channel worker, not SSH framing,
            # authentication, PTY requests, or server_factory behavior.
            channel_identities = []

            async def fake_run(session):
                channel_identities.append(session.gateway.session_identity)
                session.channel.exit(0)
                session.channel.close()

            monkeypatch.setattr(GatewaySSHSession, "_run", fake_run)
            first_channel = await first_connection.create_process(term_type="xterm")
            second_channel = await first_connection.create_process(term_type="xterm")
            await first_channel.wait()
            await second_channel.wait()
            assert channel_identities == [first_identity, first_identity]
            assert len(servers) == 1

            first_connection.close()
            await first_connection.wait_closed()

            resume_connection = await connect(
                f"hubuser+{first_identity.session_id}"
            )
            resume_server = servers[-1]
            assert resume_server is not first_server
            assert len(servers) == 2
            assert resume_server.session_identity.mode == "resume"
            assert resume_server.session_identity.session_id == first_identity.session_id
            assert resume_server.session_identity.runtime_name == first_identity.runtime_name
            resume_connection.close()
            await resume_connection.wait_closed()

            shared_connection = await connect("hubuser+shared")
            assert len(servers) == 3
            assert servers[-1].session_identity.mode == "shared"
            shared_connection.close()
            await shared_connection.wait_closed()

            with pytest.raises(asyncssh.PermissionDenied):
                await connect("hubuser+invalid")
            assert len(servers) == 4
            assert servers[-1].session_identity is None
        finally:
            listener.close()
            await listener.wait_closed()

    asyncio.run(run())
