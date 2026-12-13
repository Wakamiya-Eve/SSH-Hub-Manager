"""SH18-02. Disposable loopback SSH server, isolated HOME and actual OpenSSH preflight."""

import asyncio
from dataclasses import asdict, replace
import json
import os
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import asyncssh
import pytest

from ssh_hub_manager import config_store, enrollment, enrollment_config, enrollment_remote
from ssh_hub_manager.cli import main
from ssh_hub_manager.enrollment import Bootstrap, EnrollmentSpec, enroll
from ssh_hub_manager.enrollment_pending import lease
from ssh_hub_manager.key_store import HostPin, KeyStore


def key():
    return asyncssh.generate_private_key("ssh-ed25519")


def helper(home, public):
    return subprocess.run(shlex.split(enrollment_remote.COMMAND), cwd=home, input=public,
                          capture_output=True, env=dict(os.environ, HOME=str(home)), timeout=5)


@pytest.fixture
def lab(tmp_path, configured, monkeypatch):
    path, _, _, hosts = configured
    path.chmod(0o600)
    hosts.write_text("")
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".ssh").mkdir(mode=0o700)
    store = KeyStore()
    store.initialize()
    temporary = key()
    temp_path = store.root / "bootstrap" / "temporary"
    for file, identity in ((temp_path, temporary), (store.root / "hub_host_ed25519", key())):
        file.write_bytes(identity.export_private_key())
        file.chmod(0o600)
    home = tmp_path / "account"
    home.mkdir(mode=0o700)
    ssh = home / ".ssh"
    ssh.mkdir(mode=0o700)
    auth = ssh / "authorized_keys"
    auth.write_bytes(b"# keep\n" + temporary.export_public_key().rstrip())
    auth.chmod(0o600)
    backend = Mock()
    backend.list_sessions.return_value = []
    monkeypatch.setattr(enrollment_config, "create_backend", lambda *a, **kw: backend)
    monkeypatch.setattr(enrollment, "_password", Mock(return_value="disposable-secret"))
    monkeypatch.setattr(enrollment_config.manager, "query", Mock(side_effect=OSError))
    return SimpleNamespace(path=path, hosts=hosts, store=store, home=home, auth=auth,
                           server=key(), temporary=temporary, temp_path=temp_path,
                           backend=backend, installs=0, passwords=0, verified=0,
                           accept=True, after_install=lambda: None)


def run(lab, scenario):
    class Account(asyncssh.SSHServer):
        def password_auth_supported(self):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_password(self, username, password):
            lab.passwords += 1
            return username == "owner" and password == "disposable-secret"

        def validate_public_key(self, username, offered):
            if username != "owner" or not lab.accept:
                return False
            return offered in asyncssh.read_public_key_list(lab.auth)

    async def process(proc):
        if proc.command == "true":
            lab.verified += 1
            proc.exit(0)
            return
        if proc.command != enrollment_remote.COMMAND:
            proc.exit(1)
            return
        lab.installs += 1
        public = await proc.stdin.read()
        result = helper(lab.home, public)
        lab.after_install()
        proc.stdout.write(result.stdout)
        proc.exit(result.returncode)

    async def listen():
        async with asyncssh.listen("127.0.0.1", 0, server_factory=Account, encoding=None,
                                   server_host_keys=[lab.server], process_factory=process) as server:
            spec = EnrollmentSpec("initialize", "lab", "new", "127.0.0.1", "owner",
                                  server.get_port(), 4, lab.server.get_fingerprint())
            await asyncio.to_thread(scenario, spec)

    asyncio.run(asyncio.wait_for(listen(), 25))


def invoke(lab, spec, **kwargs):
    return enroll(spec, config_path=lab.path, expected_revision=config_store.read(lab.path).revision,
                  bootstrap=None if spec.mode == "resume" else Bootstrap(enrollment._password),
                  **kwargs)


@pytest.mark.parametrize("password", [True, False])
def test_cli_disposable_account(lab, capsys, password):
    original, temp = lab.auth.read_bytes(), lab.temp_path.read_bytes()
    bootstrap_id = lab.store.list_keys()[0].key_id

    def scenario(spec):
        command = ["--config", str(lab.path), "credential-enroll", "run", "--name", "lab"]
        args = ["--mode", "initialize", "--target-kind", "new", "--host", spec.host,
                "--user", "owner", "--port", str(spec.port),
                "--expected-fingerprint", spec.expected_fingerprint]
        code = main(command + args + (["--password"] if password else ["--key-id", bootstrap_id]))
        result = json.loads(capsys.readouterr().out)
        assert code == 0, result
        assert result["verified"] and result["saved"] and result["enabled"]
        assert result["installation"] == "added" and result["gateway"] == "unconfirmed"
        assert lab.installs == lab.verified == 1
        assert lab.passwords == enrollment._password.call_count == int(password)
        assert lab.temp_path.read_bytes() == temp
        assert not list((lab.store.root / "pending").iterdir())
        assert bootstrap_id not in lab.path.read_text() + str(result)
        assert "disposable-secret" not in lab.path.read_text() + str(result)
        saved = config_store.read(lab.path).config.targets["lab"]
        identity = lab.store.verify_saved(saved)
        assert identity.key.key_id == result["key_id"]
        assert lab.auth.read_bytes() == original + b"\n" + lab.store.public_key(identity)
        lab.temp_path.unlink()
        assert main(command + ["--mode", "verify"]) == 0
        assert lab.verified == 2
        assert invoke(lab, spec).error == "config_conflict"
        assert lab.installs == 1

    run(lab, scenario)


@pytest.mark.parametrize("incident", ["conflict", "refused", "unknown", "skipped"])
def test_resume_without_reauthorization(lab, monkeypatch, incident):
    original = lab.path.read_bytes()
    real_preflight = enrollment.preflight_target
    if incident == "conflict":
        lab.after_install = lambda: lab.path.write_bytes(original + b"# changed\n")
    if incident == "refused":
        lab.accept = False
    if incident == "unknown":
        original_install = enrollment_remote.install

        async def lost_reply(*args):
            await original_install(*args)
            raise TimeoutError

        monkeypatch.setattr(enrollment_remote, "install", lost_reply)
    if incident == "skipped":
        monkeypatch.setattr(enrollment, "preflight_target", lambda *a: SimpleNamespace(status="skipped"))

    def scenario(spec):
        progress = []
        failure = invoke(lab, spec, report=progress.append)
        assert failure.error == {"conflict": "config_conflict", "refused": "verify_failed",
                                 "unknown": "timeout", "skipped": "verify_failed"}[incident], failure
        assert not failure.saved and "lab" not in config_store.read(lab.path).config.targets
        record, = (lab.store.root / "pending").iterdir()
        assert record.stat().st_mode & 0o777 == 0o600
        assert json.loads(record.read_text())["key_id"] == failure.key_id
        for sensitive in ("disposable-secret", lab.store.list_keys()[0].key_id, str(lab.temp_path)):
            assert sensitive not in record.read_text() + str(progress) + str(asdict(failure))
        assert invoke(lab, replace(spec, name="different")).error == "config_conflict"
        assert invoke(lab, replace(spec, user="other")).error == "config_conflict"
        lab.accept = True
        monkeypatch.setattr(enrollment, "preflight_target", real_preflight)
        result = invoke(lab, spec if incident == "refused" else replace(spec, mode="resume"))
        assert result.verified and result.saved and result.key_id == failure.key_id, result
        assert not record.exists()
        assert lab.installs == lab.passwords == enrollment._password.call_count == 1
        assert lab.auth.read_bytes().count(b"ssh-ed25519") == 2

    run(lab, scenario)


@pytest.mark.parametrize("placeholder", [True, False])
def test_existing_preserves_references_and_requires_explicit_repair(lab, placeholder):
    data = lab.path.read_text().replace("enabled = true", "enabled = false")
    lab.path.write_text(data.replace("192.0.2.10", "CHANGE_ME") if placeholder else data)
    original = config_store.read(lab.path).config
    legacy = original.targets["test"].identity_file.read_bytes()
    enrollment_config.manager.query.side_effect = lambda config, apply: dict(
        revision=apply, listeners=[dict(state="failed")])

    def scenario(spec):
        spec = replace(spec, name="test", target_kind="existing")
        if not placeholder:
            assert invoke(lab, spec).error == "config_conflict"
            spec = replace(spec, mode="repair", confirm_repair=True)
        lab.backend.list_sessions.return_value = [SimpleNamespace(name="test-default")]
        assert invoke(lab, spec).error == "config_conflict"
        enrollment._password.assert_not_called()
        lab.backend.list_sessions.return_value = []
        result = invoke(lab, spec)
        assert result.saved and not result.enabled and result.gateway == "partial", result
        config = config_store.read(lab.path).config
        assert config.sessions == original.sessions
        assert not config.targets["test"].enabled
        assert original.targets["test"].identity_file.read_bytes() == legacy
        assert lab.store.verify_saved(config.targets["test"]).key.key_id == result.key_id

    run(lab, scenario)


def test_trust_and_authentication_fail_closed(lab):
    def scenario(spec):
        before = lab.path.read_bytes()
        assert invoke(lab, replace(spec, expected_fingerprint=key().get_fingerprint())).error == "trust_mismatch"
        wrong = HostPin(spec.host, spec.port, key().convert_to_public())
        lab.hosts.write_bytes(wrong.record())
        assert invoke(lab, spec).error == "trust_mismatch"
        lab.hosts.write_bytes(b"")
        assert invoke(lab, replace(spec, expected_fingerprint=wrong.fingerprint),
                      pin=wrong).error == "trust_mismatch"
        enrollment._password.assert_not_called()
        enrollment._password.return_value = "wrong"
        assert invoke(lab, spec).error == "auth_failed"
        assert lab.passwords == 1 and not lab.installs
        assert not list((lab.store.root / "identities").iterdir())
        assert not list((lab.store.root / "pending").iterdir())
        assert lab.path.read_bytes() == before

    run(lab, scenario)


def test_remote_preserves_restricted_and_unterminated_lines(lab):
    public = key().export_public_key()
    old = b'command="echo two words",restrict ' + public.rstrip() + b" note"
    lab.auth.write_bytes(old)
    assert helper(lab.home, public).stdout == b"unchanged\n"
    assert lab.auth.read_bytes() == old
    lab.auth.unlink()
    lab.auth.parent.rmdir()
    assert helper(lab.home, public).stdout == b"added\n"
    assert helper(lab.home, public).stdout == b"unchanged\n"
    assert lab.auth.read_bytes() == public
    assert lab.auth.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("unsafe", ["hard", "symbolic", "writable", "directory", "linked_dir"])
def test_unsafe_remote_files_are_untouched(lab, unsafe):
    original = lab.auth.read_bytes()
    if unsafe == "hard":
        (lab.home / "other").hardlink_to(lab.auth)
    elif unsafe == "symbolic":
        lab.auth.rename(lab.home / "other")
        lab.auth.symlink_to(lab.home / "other")
    elif unsafe == "writable":
        lab.auth.chmod(0o620)
    elif unsafe == "directory":
        lab.auth.parent.chmod(0o777)
    else:
        lab.auth.parent.rename(lab.home / "other")
        lab.auth.parent.symlink_to(lab.home / "other")
    assert helper(lab.home, key().export_public_key()).returncode != 0
    assert lab.auth.read_bytes() == original


def test_account_and_alias_exclusion(lab):
    target = config_store.read(lab.path).config.targets["test"]
    with lease(lab.store, target):
        for other in (replace(target, name="other"), replace(target, host="other")):
            with pytest.raises(config_store.Conflict), lease(lab.store, other):
                pytest.fail("overlapping enrollment")


def test_resume_after_publication_before_journal_cleanup(lab, monkeypatch):
    from ssh_hub_manager.enrollment_pending import Journal

    def scenario(spec):
        with monkeypatch.context() as patch:
            patch.setattr(Journal, "clear", Mock(side_effect=OSError))
            interrupted = invoke(lab, spec)
        assert interrupted.saved and interrupted.verified and interrupted.error == "store_failed"
        snapshot = lab.path.read_bytes()
        backup = lab.path.with_suffix(".toml.bak").read_bytes()
        result = invoke(lab, replace(spec, mode="resume"))
        assert result.saved and result.key_id == interrupted.key_id and result.error is None
        assert lab.path.read_bytes() == snapshot
        assert lab.path.with_suffix(".toml.bak").read_bytes() == backup
        assert lab.installs == lab.passwords == 1
        assert not list((lab.store.root / "pending").iterdir())

    run(lab, scenario)


def test_no_credential_on_invalid_input_stale_revision_or_busy_listener(lab, monkeypatch):
    path = lab.path
    path.write_text(path.read_text().replace("enabled = true", "enabled = false")
                    .replace("192.0.2.10", "CHANGE_ME") + "listen_port = 2203\n")
    spec = EnrollmentSpec("initialize", "test", "existing", "127.0.0.1", "owner",
                          expected_fingerprint=lab.server.get_fingerprint())
    before = path.read_bytes()
    for invalid in (dict(mode="repair"), dict(confirm_repair=True), dict(port=0),
                    dict(name="../bad"), dict(user="CHANGE_ME"), dict(connect_timeout=121),
                    dict(expected_fingerprint="")):
        assert invoke(lab, replace(spec, **invalid)).error == "invalid_input"
    assert enroll(spec, config_path=path, expected_revision="stale",
                  bootstrap=Bootstrap(enrollment._password)).error == "config_conflict"
    monkeypatch.setattr(enrollment_config, "_require_stopped",
                        Mock(side_effect=config_store.Conflict("port_busy")))
    assert invoke(lab, spec).error == "config_conflict"
    enrollment._password.assert_not_called()
    assert path.read_bytes() == before


def test_cli_rejects_inline_and_mixed_credentials_without_echo(lab, capsys):
    base = ["--config", str(lab.path), "credential-enroll", "run", "--name", "lab",
            "--mode", "initialize"]
    for options in (["--password=secret-value"], ["--password", "secret-value"],
                    ["--password", "--key-id", "secret-value"]):
        try:
            code = main(base + options)
        except SystemExit as exc:
            code = exc.code
        assert code == 2
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"error": "invalid_input"}
        assert not captured.err
    enrollment._password.assert_not_called()


def test_unsafe_config_stops_before_install(lab):
    lab.path.chmod(0o644)
    spec = EnrollmentSpec("initialize", "lab", "new", "127.0.0.1", "owner",
                          expected_fingerprint=lab.server.get_fingerprint())
    assert invoke(lab, spec).error == "store_failed"
    enrollment._password.assert_not_called()
    assert not list((lab.store.root / "identities").iterdir())


def test_removed_bootstrap_key_does_not_fall_back(lab):
    credential = Bootstrap(key_id=lab.store.list_keys()[0].key_id)
    lab.temp_path.unlink()

    def scenario(spec):
        result = enroll(spec, config_path=lab.path, expected_revision=config_store.read(lab.path).revision,
                        bootstrap=credential)
        assert result.error == "key_invalid" and not result.saved
        assert not lab.installs and not lab.passwords
        assert not list((lab.store.root / "identities").iterdir())

    run(lab, scenario)
