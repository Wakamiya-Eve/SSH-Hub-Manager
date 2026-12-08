"""SH-05: routing and binary-clean downstream handoff."""

from dataclasses import replace
import pytest

from ssh_hub_manager.gateway.dispatch import dispatch_request
from ssh_hub_manager.gateway.sftp import SFTP_COMMAND, relay_sftp
from ssh_hub_manager.gateway.shell import GatewayError


def test_sftp_uses_same_target_and_no_pty(configured, capsys):
    _, config, key, _ = configured
    captured = []
    class Replaced(Exception):
        pass
    def fake_exec(program, argv):
        captured.append((program, argv))
        raise Replaced
    with pytest.raises(Replaced):
        relay_sftp(config, "test-default", exec_process=fake_exec)
    program, argv = captured[0]
    assert program == "ssh"
    assert "-T" in argv and "-tt" not in argv
    assert argv[-3:] == ["-s", "tester@192.0.2.10", "sftp"]
    assert argv[argv.index("-i") + 1] == str(key)
    assert "StrictHostKeyChecking=yes" in argv
    assert "IdentityAgent=none" in argv
    assert capsys.readouterr().out == ""


def test_sftp_dispatch_does_not_touch_shell_or_backend(configured):
    _, config, _, _ = configured
    def forbidden(*args, **kwargs):
        pytest.fail("must not invoke shell")
    calls = []
    def sftp(c, name, **kwargs):
        calls.append((c, name))
        return 7
    assert dispatch_request(config, "test-default",
                            environ={"SSH_ORIGINAL_COMMAND": SFTP_COMMAND},
                            is_terminal=False, shell_handler=forbidden,
                            sftp_handler=sftp) == 7
    assert calls == [(config, "test-default")]


def test_shell_dispatch_unchanged(configured):
    _, config, _, _ = configured
    def forbidden(*args, **kwargs):
        pytest.fail("must not invoke SFTP")
    def shell(c, name, **kwargs):
        assert c is config and name == "test-default"
        return 9
    assert dispatch_request(config, "test-default", environ={"SSH_TTY": "/dev/pts/1"},
                            is_terminal=True, shell_handler=shell,
                            sftp_handler=forbidden) == 9


@pytest.mark.parametrize("original", ["", "sftp", "id", SFTP_COMMAND + "; id", "internal-sftp"])
def test_non_reserved_exec_is_forwarded_unchanged(configured, original):
    _, config, _, _ = configured
    calls = []
    def exec_handler(c, name, *, command, pty, environ):
        calls.append((c, name, command, pty, environ))
        return 17
    def forbidden(*args, **kwargs):
        pytest.fail("exec must not fall through to shell or SFTP")
    env = {"SSH_ORIGINAL_COMMAND": original}
    assert dispatch_request(config, "test-default", environ=env, is_terminal=False,
                            shell_handler=forbidden, sftp_handler=forbidden,
                            exec_handler=exec_handler) == 17
    assert calls == [(config, "test-default", original, False, env)]


@pytest.mark.parametrize("env,terminal", [
    ({"SSH_ORIGINAL_COMMAND": SFTP_COMMAND, "SSH_TTY": "/dev/pts/1"}, False),
    ({"SSH_ORIGINAL_COMMAND": SFTP_COMMAND}, True),
])
def test_sftp_rejects_pty(configured, env, terminal):
    _, config, _, _ = configured
    with pytest.raises(GatewayError, match="non-PTY"):
        dispatch_request(config, "test-default", environ=env, is_terminal=terminal)


def test_disabled_target_never_executes(configured):
    _, config, _, _ = configured
    config = replace(config, targets={"test": replace(config.targets["test"], enabled=False)})
    with pytest.raises(GatewayError, match="disabled"):
        relay_sftp(config, "test-default", exec_process=lambda *_: pytest.fail("exec"))


def test_exec_dispatch_uses_inbound_ssh_tty_not_local_tty(configured):
    _, config, _, _ = configured
    calls = []
    def exec_handler(c, name, *, command, pty, environ):
        calls.append((command, pty))
        return 0
    env = {"SSH_ORIGINAL_COMMAND": "stty size", "SSH_TTY": "/dev/pts/9"}
    assert dispatch_request(config, "test-default", environ=env, is_terminal=True,
                            exec_handler=exec_handler) == 0
    assert calls == [("stty size", True)]
