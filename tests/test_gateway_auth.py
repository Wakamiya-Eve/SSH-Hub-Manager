from __future__ import annotations

import asyncio

import asyncssh

from ssh_hub_manager.gateway.channel_gateway import GatewaySSHServer


_TEST_TIMEOUT = 10


async def _bounded(awaitable, operation: str):
    """Keep local SSH integration tests from hanging indefinitely."""
    try:
        return await asyncio.wait_for(awaitable, timeout=_TEST_TIMEOUT)
    except asyncio.TimeoutError as exc:
        raise AssertionError(
            f"AsyncSSH {operation} timed out after {_TEST_TIMEOUT}s"
        ) from exc


def test_asyncssh_public_key_auth_accepts_session_selectors(configured, tmp_path):
    _, config, _, _ = configured
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    authorized_keys = tmp_path / "authorized_keys"
    authorized_keys.write_bytes(client_key.export_public_key())
    authorized_keys.chmod(0o600)

    servers: list[GatewaySSHServer] = []
    connections = []

    def server_factory():
        server = GatewaySSHServer(
            config, "test-default", "hubuser", tmp_path / "Xauthority"
        )
        servers.append(server)
        return server

    async def run():
        listener = await _bounded(
            asyncssh.listen(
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
                # Match the production listener and keep this test independent
                # of DNS configuration and long SSH login grace periods.
                rdns_lookup=False,
                login_timeout=5,
            ),
            "listener startup",
        )

        async def connect(username: str):
            connection = await _bounded(
                asyncssh.connect(
                    "127.0.0.1",
                    port=listener.get_port(),
                    username=username,
                    client_keys=[client_key],
                    known_hosts=None,
                    preferred_auth=["publickey"],
                    public_key_auth=True,
                    password_auth=False,
                    kbdint_auth=False,
                    connect_timeout=5,
                    login_timeout=5,
                ),
                f"public-key authentication for {username!r}",
            )
            connections.append(connection)
            return connection

        async def close_connection(connection):
            connection.close()
            await _bounded(connection.wait_closed(), "client connection close")

        try:
            # Verify the real SSH public-key handshake for each supported
            # username. Session-channel behavior and multiple channels on one
            # transport are covered by deterministic callback tests in
            # test_channel_gateway.py; this test deliberately does not create
            # shell processes or wait on PTY/channel teardown.
            first_connection = await connect("hubuser")
            assert len(servers) == 1
            first_server = servers[0]
            first_identity = first_server.session_identity
            assert first_identity is not None
            assert first_identity.mode == "create"
            assert len(first_identity.session_id or "") == 32
            await close_connection(first_connection)

            resume_connection = await connect(
                f"hubuser+{first_identity.session_id}"
            )
            assert len(servers) == 2
            resume_server = servers[1]
            assert resume_server is not first_server
            assert resume_server.session_identity is not None
            assert resume_server.session_identity.mode == "resume"
            assert resume_server.session_identity.session_id == first_identity.session_id
            assert resume_server.session_identity.runtime_name == first_identity.runtime_name
            await close_connection(resume_connection)

            shared_connection = await connect("hubuser+shared")
            assert len(servers) == 3
            shared_identity = servers[2].session_identity
            assert shared_identity is not None
            assert shared_identity.mode == "shared"
            assert shared_identity.runtime_name == "test-default"
            await close_connection(shared_connection)
        finally:
            for connection in connections:
                if not connection.is_closed():
                    connection.close()
                    try:
                        await _bounded(
                            connection.wait_closed(), "cleanup connection close"
                        )
                    except AssertionError:
                        pass
            listener.close()
            await _bounded(listener.wait_closed(), "listener close")

    asyncio.run(run())
