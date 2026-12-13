"""SH18-01: disposable secrets and loopback endpoints only."""

import asyncio
from dataclasses import asdict, replace
import json
import os
import stat
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

from ssh_hub_manager import enrollment, key_store
from ssh_hub_manager.cli import main
from ssh_hub_manager.enrollment import Probes, TrustError, verify
from ssh_hub_manager.key_store import HostPin, KeyStore, KeyStoreError


def private():
    return asyncssh.generate_private_key("ssh-ed25519")


def put(path, data, mode=0o600):
    path.write_bytes(data)
    path.chmod(mode)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir(mode=0o700)
    store = KeyStore()
    assert store.list_keys() == ()
    assert not store.root.exists()
    store.initialize()
    put(store.root / "hub_host_ed25519", private().export_private_key())
    return store


def test_keys_are_opaque_revalidated_and_never_consumed(store, configured, capsys):
    path = store.root / "bootstrap" / "my-secret-name"
    key = private()
    put(path, key.export_private_key(), 0o400)
    source = path.read_bytes()
    before = configured[0].read_bytes()
    assert main(["--config", str(configured[0]), "credential-enroll", "keys"]) == 0
    output = capsys.readouterr().out
    view, = store.list_keys()
    assert json.loads(output) == [asdict(view)]
    assert view.fingerprint == key.get_fingerprint()
    assert path.name not in output and str(path.parent) not in output and "PRIVATE" not in output
    assert store.bootstrap_key(view.key_id).public_data == key.public_data
    assert path.read_bytes() == source
    path.chmod(0o600)
    put(path, private().export_private_key())
    with pytest.raises(KeyStoreError):
        store.bootstrap_key(view.key_id)
    path.unlink()
    with pytest.raises(KeyStoreError):
        store.bootstrap_key("../hub_host_ed25519")
    assert configured[0].read_bytes() == before


def test_bad_bootstrap_entries_excluded(store, tmp_path):
    base = store.root / "bootstrap"
    gateway = store.root / "hub_host_ed25519"
    key = private()
    put(base / "gateway-copy", gateway.read_bytes())
    put(base / "hub_host_ed25519", private().export_private_key())
    put(base / "locked", key.export_private_key("pkcs8-pem", passphrase="test-only"))
    put(base / "world", key.export_private_key(), 0o644)
    put(base / "invalid", b"not a key")
    put(base / "public", key.export_public_key())
    put(base / "huge", b"x" * 65537)
    (base / "directory").mkdir()
    os.mkfifo(base / "pipe")
    external = tmp_path / "outside"
    put(external, key.export_private_key())
    (base / "link").symlink_to(external)
    os.link(external, base / "hard")
    assert store.list_keys() == ()
    gateway.chmod(0o644)
    with pytest.raises(KeyStoreError):
        store.list_keys()


def test_private_root_and_partition_integrity(store, tmp_path):
    for path in [store.root, *[store.root / name for name in
                              ("bootstrap", "identities", "known_hosts", "pending")]]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700
    base = store.root / "bootstrap"
    base.chmod(0o750)
    with pytest.raises(KeyStoreError):
        store.initialize()
    base.rmdir()
    base.symlink_to(tmp_path)
    with pytest.raises(KeyStoreError):
        store.list_keys()


def test_wrong_owner_rejected(store, monkeypatch):
    monkeypatch.setattr(key_store.os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(KeyStoreError):
        store.list_keys()


def test_project_pair_bound_to_account_and_host(store, configured):
    target = configured[1].targets["test"]
    pin = HostPin(target.host, target.port, private().convert_to_public())
    identity = store.create_identity(target, pin)
    other = store.create_identity(replace(target, name="other", user="ops"), pin)
    assert identity.key.fingerprint != other.key.fingerprint
    assert identity.key.algorithm == "ssh-ed25519"
    assert identity.known_hosts_file.read_bytes().startswith(b"192.0.2.10 ssh-ed25519 ")
    assert identity.known_hosts_file.read_bytes().count(b"\n") == 1
    for path in (store.root / "identities").iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert store.verify_identity(target, pin, identity.key.key_id) == identity
    for change in (dict(name="other"), dict(host="elsewhere"), dict(port=2022), dict(user="ops")):
        with pytest.raises(KeyStoreError):
            store.verify_identity(replace(target, **change), pin, identity.key.key_id)
    with pytest.raises(KeyStoreError):
        store.verify_identity(target, replace(pin, public_key=private()), identity.key.key_id)
    with pytest.raises(KeyStoreError):
        store.verify_identity(target, pin, "../../hub_host_ed25519")


@pytest.mark.parametrize("entry", ["private", "public", "metadata", "trust"])
def test_project_file_tamper(store, configured, entry):
    target = configured[1].targets["test"]
    pin = HostPin(target.host, target.port, private().convert_to_public())
    project = store.create_identity(target, pin)
    paths = {"private": project.identity_file, "public": project.identity_file.with_suffix(".pub"),
             "metadata": project.identity_file.with_suffix(".json"), "trust": project.known_hosts_file}
    put(paths[entry], private().export_private_key())
    with pytest.raises(KeyStoreError):
        store.verify_identity(target, pin, project.key.key_id)


def test_exclusive_create_rolls_back_only_new_files(store, configured, monkeypatch):
    target = configured[1].targets["test"]
    pin = HostPin(target.host, target.port, private().convert_to_public())
    monkeypatch.setattr(key_store.secrets, "token_hex", lambda _: "a" * 32)
    existing = store.root / "known_hosts" / ("a" * 32)
    put(existing, b"preserve this")
    with pytest.raises(FileExistsError):
        store.create_identity(target, pin)
    assert existing.read_bytes() == b"preserve this"
    assert not list((store.root / "identities").iterdir())


def test_probe_confirmation_binds_actor_endpoint_key_and_deadline(configured, monkeypatch):
    _, config, _, trust = configured
    trust.write_text("")
    host_key = private().convert_to_public()
    fetch = AsyncMock(return_value=host_key)
    monkeypatch.setattr(asyncssh, "get_server_host_key", fetch)
    probes = Probes()
    host = config.targets["test"].host
    args = dict(actor="owner", host=host, port=22, expected_fingerprint=host_key.get_fingerprint())
    with pytest.raises(TrustError):
        asyncio.run(probes.probe(config, host, 2222, actor="owner"))
    fetch.assert_not_called()

    def issue():
        return asyncio.run(probes.probe(config, host, 22, actor="owner"))

    for change in (dict(actor="other"), dict(host="elsewhere"), dict(port=2222),
                   dict(expected_fingerprint="wrong")):
        with pytest.raises(TrustError):
            probes.confirm(config, issue().probe_id, **{**args, **change})
    probe = issue()
    assert probe.trust == "unknown"
    assert probes.confirm(config, probe.probe_id, **args).public_key == host_key
    with pytest.raises(TrustError):
        probes.confirm(config, probe.probe_id, **args)
    assert not trust.read_bytes()
    probe = issue()
    trust.write_bytes(host.encode() + b" " + private().export_public_key())
    with pytest.raises(TrustError):
        probes.confirm(config, probe.probe_id, **args)
    mismatch = issue()
    assert mismatch.trust == "mismatch"
    trust.write_bytes(host.encode() + b" " + host_key.export_public_key())
    with pytest.raises(TrustError):
        probes.confirm(config, mismatch.probe_id, **args)
    assert issue().trust == "known"
    now = enrollment.monotonic()
    monkeypatch.setattr(enrollment, "monotonic", lambda: now)
    probe = issue()
    now += 300
    with pytest.raises(TrustError):
        probes.confirm(config, probe.probe_id, **args)


def test_nondefault_port_revocation_and_conflicts(configured):
    _, config, _, hosts = configured
    target = replace(config.targets["test"], port=2222)
    pin = HostPin(target.host, target.port, private().convert_to_public())
    assert pin.record().startswith(b"[192.0.2.10]:2222 ")
    hosts.write_bytes(replace(pin, port=22).record())
    assert enrollment._trust(config, target, pin) == "unknown"
    hosts.write_bytes(pin.record() + b"@revoked " + pin.record())
    assert enrollment._trust(config, target, pin) == "mismatch"
    hosts.write_text("broken record\n")
    with pytest.raises(TrustError):
        enrollment._trust(config, target, pin)


def test_cli_failures_are_redacted(configured, store, monkeypatch, capsys):
    path, config, *_ = configured
    args = ["--config", str(path), "credential-enroll"]
    assert main(["--config", str(path.with_name("absent")), "credential-enroll", "keys"]) == 2
    assert json.loads(capsys.readouterr().out) == {"error": "invalid_config"}
    assert main(args + ["probe", "--name", "missing"]) == 2
    monkeypatch.setattr(asyncssh, "get_server_host_key", AsyncMock(side_effect=TimeoutError))
    assert main(args + ["probe", "--name", "test"]) == 6
    put(configured[2], private().export_private_key())
    call = Mock(return_value=Mock(status="skipped", ok=True, detail="sensitive-path"))
    monkeypatch.setattr(enrollment, "preflight_target", call)
    assert main(args + ["run", "--mode", "verify", "--name", "test"]) == 4
    output = capsys.readouterr().out
    assert "sensitive-path" not in output and str(path.parent) not in output
    assert not json.loads(output.splitlines()[-1])["saved"]
    disabled = replace(config.targets["test"], enabled=False)
    assert not verify(replace(config, targets={"test": disabled}), disabled, store)
    call.assert_called_once()


def test_real_loopback_probe_and_project_preflight(store, configured, capsys):
    path, _, _, hosts = configured
    hosts.write_text("")
    server_key = private()
    commands = []
    allowed = []

    class Server(asyncssh.SSHServer):
        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return username == "tester" and key in allowed

    def process(proc):
        commands.append(proc.command)
        proc.exit(0)

    async def run():
        async with asyncssh.listen("127.0.0.1", 0, server_factory=Server,
                                   server_host_keys=[server_key], process_factory=process) as listener:
            from ssh_hub_manager.config import load_config
            port = listener.get_port()
            path.write_text(path.read_text().replace("192.0.2.10", "127.0.0.1")
                            .replace("port = 22\n", f"port = {port}\n"))
            config = load_config(path)
            target = config.targets["test"]
            before = path.read_bytes()
            args = ["--config", str(path), "credential-enroll"]
            assert await asyncio.to_thread(main, args + ["probe", "--name", "test"]) == 0
            data = json.loads(capsys.readouterr().out)
            assert data["trust"] == "unknown"
            assert data["fingerprint"] == server_key.get_fingerprint()
            assert not commands and not hosts.read_bytes()
            probes = Probes()
            probe = await probes.probe(config, target.host, port, actor="owner")
            pin = probes.confirm(config, probe.probe_id, actor="owner", host=target.host,
                                 port=port, expected_fingerprint=server_key.get_fingerprint())
            identity = store.create_identity(target, pin)
            saved = replace(target, identity_file=identity.identity_file,
                            known_hosts_file=identity.known_hosts_file)
            candidate = replace(config, targets={"test": saved})
            assert not await asyncio.to_thread(verify, candidate, saved, store)
            allowed.append(asyncssh.read_public_key(identity.identity_file.with_suffix(".pub")))
            assert await asyncio.to_thread(verify, candidate, saved, store)
            assert commands == ["true"]
            assert path.read_bytes() == before and not hosts.read_bytes()

    asyncio.run(asyncio.wait_for(run(), 20))


def test_external_verification_rejects_reserved_identities(store, configured, monkeypatch):
    _, config, filename, _ = configured
    call = Mock()
    monkeypatch.setattr(enrollment, "preflight_target", call)
    bootstrap = store.root / "bootstrap" / "reserved"
    gateway = store.root / "hub_host_ed25519"
    put(bootstrap, private().export_private_key())
    put(filename, gateway.read_bytes())
    for path in (bootstrap, gateway, filename):
        target = replace(config.targets["test"], identity_file=path)
        with pytest.raises(KeyStoreError):
            verify(replace(config, targets={"test": target}), target, store)
    call.assert_not_called()


def test_managed_private_file_requires_correct_public_binding(store, configured):
    original = configured[1].targets["test"]
    pin = HostPin(original.host, 22, private().convert_to_public())
    project = store.create_identity(original, pin)
    saved = replace(original, identity_file=project.identity_file, known_hosts_file=project.known_hosts_file)
    assert store.verify_saved(saved) == project
    with pytest.raises(KeyStoreError):
        store.verify_saved(replace(saved, known_hosts_file=None))
    project.identity_file.chmod(0o644)
    with pytest.raises(KeyStoreError):
        store.verify_saved(saved)


def test_no_key_on_mismatched_pin(store, configured):
    target = configured[1].targets["test"]
    with pytest.raises(KeyStoreError):
        store.create_identity(target, HostPin("other", 22, private().convert_to_public()))
    assert not list((store.root / "identities").iterdir())
