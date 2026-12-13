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


def test_apply_lease_drain_retry_and_unchanged_transport(multi):
    import pwd
    instance, (first, second), host = multi
    path = instance.path
    initial = path.read_text()

    async def apply(text):
        path.write_text(text)
        revision = manager.read(path).revision
        result = await exchange(instance, "apply " + revision)
        assert result["revision"] == revision
        return result["listeners"]

    async def check():
        await instance.start()
        original = instance.groups["test-default"]
        previous = instance.revision
        try:
            async with asyncssh.connect(
                "127.0.0.1", first, username=pwd.getpwuid(os.geteuid()).pw_name,
                client_keys=[host], agent_path=None, config=None,
                known_hosts=([host.convert_to_public()], [], []),
            ) as conn:
                disabled = initial + "enabled = false\n"
                instance.backend.list_sessions.return_value = [SessionState("second", 0)]
                assert (await apply(disabled))[1]["state"] == "recovery"
                with pytest.raises(manager.StaleRevision):
                    await exchange(instance, "apply " + previous)
                instance.backend.list_sessions.return_value = []
                assert (await apply(disabled))[1]["state"] == "stopped"
                with socket.socket() as busy:
                    busy.bind(("127.0.0.2", second))
                    busy.listen()
                    assert (await apply(initial))[1]["state"] == "failed"
                assert (await apply(initial))[1]["state"] == "listening"
                assert instance.groups["test-default"] is original
                assert (await apply(initial.split("[sessions.second]")[0]))[0]["state"] == "listening"
                assert set(instance.groups) == {"test-default"}
                assert not conn.is_closed()
                # Even stopping this listener must not kill an established transport.
                await apply(initial.split("[sessions.second]")[0] + "enabled = false\n")
                assert instance.groups == {}
                assert not conn.is_closed()
                with pytest.raises(ConnectionRefusedError):
                    await asyncio.open_connection("127.0.0.1", first)
                assert (await apply(initial))[0]["state"] == "listening"
        finally:
            await instance.close()

    asyncio.run(asyncio.wait_for(check(), 15))


def test_singleton_and_real_control_socket_when_available(multi, monkeypatch):
    instance, _, _ = multi
    try:
        with socket.socket(socket.AF_UNIX):
            pass
    except PermissionError:
        pytest.skip("environment prohibits named Unix sockets")
    monkeypatch.setattr(manager, "create_backend", lambda *a, **kw: instance.backend)
    config = manager.read(instance.path).config

    async def check():
        task = asyncio.create_task(manager.serve_all(config, instance.host_key))
        try:
            while not task.done():
                try:
                    result = await asyncio.to_thread(manager.query, config)
                    break
                except ConnectionRefusedError:
                    await asyncio.sleep(.02)
            else:
                await task
                pytest.fail("Gateway exited")
            assert result["pid"] == os.getpid()
            with pytest.raises(OSError):
                await manager.serve_all(config, instance.host_key)
            assert await asyncio.to_thread(manager.query, config, apply=result["revision"]) == result
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(check(), 10))


def test_host_alias_change_keeps_listeners_and_existing_channel_policy(multi):
    from ssh_hub_manager.gateway.channel_gateway import GatewaySSHServer
    from ssh_hub_manager.gateway.shell import GatewayError

    instance, _, _ = multi
    server = GatewaySSHServer(instance.initial, "test-default", "hub", instance.path.parent / "xauth")

    async def check():
        try:
            await instance.start()
            listeners = {name: stack for name, (_, stack) in instance.groups.items()}
            text = instance.path.read_text().replace("[targets.test]", "[targets.lab]").replace(
                'target = "test"', 'target = "lab"')
            instance.path.write_text(text)
            await instance.apply()
            assert len(listeners) == 2
            assert listeners == {name: stack for name, (_, stack) in instance.groups.items()}
            current = await server.channel_policy()
            assert current.sessions["test-default"].target == "lab"
            instance.path.write_text(text.replace('user = "tester"', 'user = "different"'))
            with pytest.raises(GatewayError):
                await server.channel_policy(recover=True)
        finally:
            await instance.close()

    asyncio.run(check())
