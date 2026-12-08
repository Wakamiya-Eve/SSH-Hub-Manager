"""SH-02 tests: the same trust boundary applies to every outbound mode."""

from dataclasses import replace
import subprocess

import pytest

from ssh_hub_manager.config import ConfigError, load_config
from ssh_hub_manager.preflight import preflight_target, preflight_targets
from ssh_hub_manager.transport import SSHTransportError, build_target_command


@pytest.mark.parametrize("mode,tail,pty", [
    ("preflight", ["tester@192.0.2.10", "true"], "-T"),
    ("shell", ["tester@192.0.2.10"], "-tt"),
    ("sftp", ["-s", "tester@192.0.2.10", "sftp"], "-T"),
])
def test_shared_authentication_options(configured, mode, tail, pty):
    _, config, key, known_hosts = configured
    argv = build_target_command(config, "test", mode=mode)
    assert argv[-len(tail):] == tail
    assert pty in argv
    assert argv[argv.index("-i") + 1] == str(key)
    for option in ("BatchMode=yes", "StrictHostKeyChecking=yes",
                   "IdentitiesOnly=yes", "IdentityAgent=none",
                   "ForwardAgent=no", "PasswordAuthentication=no",
                   "UpdateHostKeys=no", "GlobalKnownHostsFile=/dev/null"):
        assert option in argv
    assert f'UserKnownHostsFile="{known_hosts}"' in argv
    assert argv[argv.index("-F") + 1] == "/dev/null"
    assert ("ServerAliveInterval=30" in argv) == (mode != "preflight")


def test_per_target_known_hosts_and_named_provider(configured, tmp_path):
    path, _, _, _ = configured
    override = tmp_path / "other known_hosts"
    override.touch()
    raw = path.read_text().replace("providers.hub_local", "providers.office")
    raw = raw.replace('credential_provider = "hub_local"', 'credential_provider = "office"')
    raw = raw.replace('connect_timeout = 4', f'connect_timeout = 4\nknown_hosts_file = "{override}"\n')
    path.write_text(raw)
    config = load_config(path)
    argv = build_target_command(config, "test", mode="sftp", timeout=12)
    assert f'UserKnownHostsFile="{override}"' in argv
    assert "ConnectTimeout=12" in argv


@pytest.mark.parametrize("mode", ["preflight", "shell", "sftp", "exec"])
def test_missing_key_fails_all_modes(configured, mode):
    _, config, key, _ = configured
    key.unlink()
    kwargs = {"exec_command": "true"} if mode == "exec" else {}
    with pytest.raises(SSHTransportError, match="identity file not found"):
        build_target_command(config, "test", mode=mode, **kwargs)


def test_wrong_owner_rejected(configured, monkeypatch):
    _, config, key, _ = configured
    monkeypatch.setattr("ssh_hub_manager.credentials.os.geteuid", lambda: key.stat().st_uid + 1)
    with pytest.raises(SSHTransportError, match="owned by the Hub runtime user"):
        build_target_command(config, "test", mode="shell")


def test_writable_known_hosts_rejected(configured):
    _, config, _, known_hosts = configured
    known_hosts.chmod(0o666)
    with pytest.raises(SSHTransportError, match="not group/world writable"):
        build_target_command(config, "test", mode="sftp")


@pytest.mark.parametrize("scope", ["global", "target"])
def test_config_cannot_disable_host_verification(configured, scope):
    path, _, _, _ = configured
    raw = path.read_text()
    if scope == "global":
        raw = raw.replace("strict_host_key_checking = true", "strict_host_key_checking = false")
    else:
        raw = raw.replace("connect_timeout = 4", "connect_timeout = 4\nstrict_host_key_checking = false")
    path.write_text(raw)
    with pytest.raises(ConfigError, match="must remain true"):
        load_config(path)


def test_programmatic_config_cannot_disable_host_verification(configured):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match="mandatory"):
        build_target_command(replace(config, strict_host_key_checking=False), "test", mode="shell")


@pytest.mark.parametrize("host", ["-bad", "user@host", "ssh://host", "host;command"])
def test_invalid_host_rejected(configured, host):
    path, _, _, _ = configured
    path.write_text(path.read_text().replace("192.0.2.10", host))
    with pytest.raises(ConfigError, match="valid SSH host"):
        load_config(path)


def test_ipv6_and_nondefault_port(configured):
    path, _, _, _ = configured
    path.write_text(path.read_text().replace("192.0.2.10", "2001:db8::1").replace("port = 22", "port = 2222"))
    argv = build_target_command(load_config(path), "test", mode="sftp")
    assert argv[-2:] == ["tester@2001:db8::1", "sftp"]
    assert argv[argv.index("-p") + 1] == "2222"


def test_optional_remote_command_is_shell_only(configured):
    _, config, _, _ = configured
    command = "exec bash -i"
    assert build_target_command(config, "test", mode="shell", shell_command=command)[-1] == command
    with pytest.raises(SSHTransportError, match="shell_command"):
        build_target_command(config, "test", mode="sftp", shell_command=command)
    with pytest.raises(SSHTransportError, match="shell_command"):
        build_target_command(config, "test", mode="exec", shell_command=command)
    with pytest.raises(SSHTransportError, match="exec_command"):
        build_target_command(config, "test", mode="shell", exec_command=command)


def test_unknown_and_disabled_target(configured):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match="Unknown target"):
        build_target_command(config, "missing", mode="shell")
    disabled = replace(config.targets["test"], enabled=False)
    with pytest.raises(SSHTransportError, match="disabled"):
        build_target_command(replace(config, targets={"test": disabled}), "test", mode="sftp")


def test_host_key_failure_is_not_retried_or_accepted(configured):
    _, config, _, _ = configured
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs["stdin"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 255, stdout="", stderr="Host key verification failed.")

    result = preflight_target(config.targets["test"], config, which=lambda _: "/usr/bin/ssh", run=run)
    assert result.status == "failed"
    assert "Host key verification failed" in result.detail
    assert len(calls) == 1


def test_batch_continues_after_failure(configured):
    _, config, _, _ = configured
    original = config.targets["test"]
    config = replace(config, targets={"test": original, "other": replace(original, name="other")})
    codes = iter([255, 0])

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, next(codes), stdout="", stderr="")

    results = preflight_targets(config, which=lambda _: "/usr/bin/ssh", run=run)
    assert [item.status for item in results] == ["failed", "connected"]


def test_literal_paths_reject_openssh_expansion(configured, tmp_path):
    _, config, _, _ = configured
    bad = tmp_path / "key-%h"
    bad.touch(mode=0o600)
    target = replace(config.targets["test"], identity_file=bad)
    with pytest.raises(SSHTransportError, match="literal OpenSSH path"):
        build_target_command(replace(config, targets={"test": target}), "test", mode="shell")


@pytest.mark.parametrize("pty,expected", [(False, "-T"), (True, "-tt")])
def test_exec_mode_preserves_command_and_inbound_pty(configured, pty, expected):
    _, config, key, known_hosts = configured
    remote = "printf '%s\\n' 'two words'; printf 'done\\n'"
    argv = build_target_command(config, "test", mode="exec", exec_command=remote, pty=pty)
    assert argv[-2:] == ["tester@192.0.2.10", remote]
    assert expected in argv
    assert ("-tt" in argv) is pty
    assert ("-T" in argv) is (not pty)
    assert argv[argv.index("-i") + 1] == str(key)
    assert f'UserKnownHostsFile="{known_hosts}"' in argv


def test_exec_mode_preserves_empty_command(configured):
    _, config, _, _ = configured
    assert build_target_command(config, "test", mode="exec", exec_command="")[-1] == ""


@pytest.mark.parametrize("kwargs,match", [
    ({}, "requires exec_command"),
    ({"exec_command": "id\x00whoami"}, "must not contain NUL"),
    ({"exec_command": "id", "pty": 1}, "pty is only valid"),
])
def test_exec_mode_rejects_invalid_contract(configured, kwargs, match):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match=match):
        build_target_command(config, "test", mode="exec", **kwargs)


def test_exec_x11_uses_untrusted_forwarding(configured):
    _, config, _, _ = configured
    argv = build_target_command(
        config, "test", mode="exec", exec_command="xclock", x11_forwarding=True
    )
    assert "-X" in argv
    assert "-Y" not in argv
    assert argv[-2:] == ["tester@192.0.2.10", "xclock"]


def test_shell_x11_uses_untrusted_forwarding(configured):
    _, config, _, _ = configured
    argv = build_target_command(config, "test", mode="shell", x11_forwarding=True)
    assert "-X" in argv
    assert argv[-1] == "tester@192.0.2.10"


@pytest.mark.parametrize("mode,kwargs", [
    ("preflight", {"x11_forwarding": True}),
    ("sftp", {"x11_forwarding": True}),
    ("sftp", {"x11_forwarding": True}),
    ("exec", {"exec_command": "id", "x11_forwarding": 1}),
])
def test_x11_contract_is_limited_to_boolean_shell_or_exec(configured, mode, kwargs):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match="X11 forwarding"):
        build_target_command(config, "test", mode=mode, **kwargs)
