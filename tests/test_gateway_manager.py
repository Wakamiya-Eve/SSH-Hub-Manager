"""Unified Gateway integration using real TCP listeners and a Unix socket pair."""
import asyncio
from contextlib import ExitStack
import os
import socket
from unittest.mock import Mock

import asyncssh
import pytest

from ssh_hub_manager.backends import SessionState
from ssh_hub_manager.config import load_config
from ssh_hub_manager.gateway import manager


@pytest.fixture
def multi(configured, tmp_path):
    path, config, *_ = configured
    with ExitStack() as stack:
        ports = []
        for _ in range(2):
            sock = stack.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            stack.enter_context(socket.socket()).bind(("127.0.0.2", port))
            ports.append(port)
    path.write_text(path.read_text().replace('"tmux"', '"dtach"').replace(
        'listen_host = "127.0.0.1"', 'listen_hosts = ["127.0.0.1", "127.0.0.2"]'
    ) + f'''listen_port = {ports[0]}
[sessions.second]
target = "test"
listen_port = {ports[1]}
''')
    path.chmod(0o600)
    host = asyncssh.generate_private_key("ssh-ed25519")
    key = tmp_path / "host"
    key.write_bytes(host.export_private_key())
    key.chmod(0o600)
    config.client_auth.authorized_keys_file.write_bytes(host.export_public_key())
    backend = Mock()
    backend.list_sessions.return_value = []
    return manager.Manager(load_config(path), key, backend), ports, host


async def exchange(instance, command="status"):
    client, server = socket.socketpair()
    with client, server:
        client.settimeout(3)
        reader, writer = await asyncio.open_connection(sock=server)
        task = asyncio.create_task(instance.handle(reader, writer))
        try:
            return await asyncio.to_thread(manager._exchange, client, command)
        finally:
            await task


def test_two_ports_two_addresses_one_process(multi, monkeypatch):
    instance, ports, host = multi
    from ssh_hub_manager.gateway import channel_gateway
    seen = []
    original = channel_gateway.GatewaySSHServer

    def factory(config, name, *args):
        seen.append(name)
        return original(config, name, *args)

    monkeypatch.setattr(channel_gateway, "GatewaySSHServer", factory)

    async def check():
        try:
            await instance.start()
            report = await exchange(instance)
            assert report["pid"] == os.getpid()
            assert [row["port"] for row in report["listeners"]] == ports
            for row in report["listeners"]:
                assert row["addresses"] == ["127.0.0.1", "127.0.0.2"]
                for address in row["addresses"]:
                    assert await asyncssh.get_server_host_key(address, row["port"]) == host.convert_to_public()
            assert seen == ["test-default"] * 2 + ["second"] * 2
            with pytest.raises(OSError):
                await exchange(instance, "arbitrary")
        finally:
            await instance.close()
        for port in ports:
            for ip in ("127.0.0.1", "127.0.0.2"):
                with pytest.raises(ConnectionRefusedError):
                    await asyncio.open_connection(ip, port)

    asyncio.run(asyncio.wait_for(check(), 10))


def test_failure_rolls_back_only_the_affected_addresses(multi):
    instance, ports, host = multi

    async def check():
        with socket.socket() as occupied:
            occupied.bind(("127.0.0.2", ports[1]))
            occupied.listen()
            try:
                await instance.start()
                assert instance.rows[1]["error"] == "bind_failed"
                assert not instance.rows[1]["addresses"]
                with pytest.raises(ConnectionRefusedError):
                    await asyncio.open_connection("127.0.0.1", ports[1])
                assert await asyncssh.get_server_host_key("127.0.0.2", ports[0]) == host.convert_to_public()
            finally:
                await instance.close()

    asyncio.run(asyncio.wait_for(check(), 10))


def test_disabled_target_only_resumes_live_template(multi):
    instance, _, _ = multi
    instance.path.write_text(instance.path.read_text().replace("enabled = true", "enabled = false"))
    instance.backend.list_sessions.return_value = [SessionState("second", 0)]

    async def check():
        try:
            await instance.start()
            assert [row["state"] for row in instance.rows] == ["stopped", "recovery"]
        finally:
            await instance.close()

    asyncio.run(check())


def test_foreign_peer_refused():
    import struct
    peer = Mock()
    peer.getsockopt.return_value = struct.pack("3i", 123, os.geteuid() + 1, 0)
    with pytest.raises(PermissionError):
        manager._check_peer(peer)
