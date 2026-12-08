"""SH-10: transparent SSH exec forwarding without a persistence backend."""

from dataclasses import replace

import pytest

from ssh_hub_manager.gateway.exec import relay_exec
from ssh_hub_manager.gateway.dispatch import dispatch_request
from ssh_hub_manager.transport import SSHTransportError


class Replaced(Exception):
    pass


def _capture_exec(calls):
    def fake(program, argv):
        calls.append((program, argv))
        raise Replaced
    return fake


def test_exec_replaces_gateway_with_target_ssh_and_preserves_command(configured):
    _, config, key, known_hosts = configured
    calls = []
    command = "printf '%s\\n' 'two words'; echo $(hostname)"
    with pytest.raises(Replaced):
        relay_exec(config, "test-default", command=command,
                   exec_process=_capture_exec(calls), environ={})
    program, argv = calls[0]
    assert program == "ssh"
    assert argv[-2:] == ["tester@192.0.2.10", command]
    assert "-T" in argv and "-tt" not in argv
    assert argv[argv.index("-i") + 1] == str(key)
    assert f'UserKnownHostsFile="{known_hosts}"' in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "IdentityAgent=none" in argv


def test_exec_requests_downstream_pty_only_when_inbound_pty_exists(configured):
    _, config, _, _ = configured
    calls = []
    with pytest.raises(Replaced):
        relay_exec(config, "test-default", command="stty size", pty=True,
                   exec_process=_capture_exec(calls), environ={})
    argv = calls[0][1]
    assert argv[-2:] == ["tester@192.0.2.10", "stty size"]
    assert "-tt" in argv and "-T" not in argv


def test_exec_preserves_empty_command(configured):
    _, config, _, _ = configured
    calls = []
    with pytest.raises(Replaced):
        relay_exec(config, "test-default", command="",
                   exec_process=_capture_exec(calls), environ={})
    assert calls[0][1][-2:] == ["tester@192.0.2.10", ""]


@pytest.mark.parametrize("command", [
    pytest.param("id\x00whoami", id="actual-nul"),
    pytest.param(None, id="none"),
    pytest.param(7, id="non-string"),
])
def test_exec_rejects_invalid_command_before_process_replacement(configured, command):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match="without NUL"):
        relay_exec(config, "test-default", command=command,
                   exec_process=lambda *_: pytest.fail("must not exec"), environ={})


def test_exec_does_not_depend_on_configured_session_backend(configured):
    _, config, _, _ = configured
    config = replace(config, session_backend=replace(
        config.session_backend, kind="unavailable-runtime", command="not-installed"
    ))
    calls = []
    with pytest.raises(Replaced):
        relay_exec(config, "test-default", command="id",
                   exec_process=_capture_exec(calls), environ={})
    assert calls[0][1][-1] == "id"


def test_exec_fails_closed_for_unknown_or_disabled_session(configured):
    _, config, _, _ = configured
    with pytest.raises(SSHTransportError, match="unknown session"):
        relay_exec(config, "missing", command="id",
                   exec_process=lambda *_: pytest.fail("must not exec"), environ={})
    disabled = replace(config.targets["test"], enabled=False)
    config = replace(config, targets={"test": disabled})
    with pytest.raises(SSHTransportError, match="disabled"):
        relay_exec(config, "test-default", command="id",
                   exec_process=lambda *_: pytest.fail("must not exec"), environ={})


def test_exec_dispatch_uses_exec_handler_not_shell_or_sftp(configured):
    _, config, _, _ = configured
    calls = []
    def exec_handler(c, name, *, command, pty, environ):
        calls.append((c, name, command, pty))
        return 23
    def forbidden(*args, **kwargs):
        pytest.fail("exec request reached the wrong handler")
    command = "python3 -c 'print(1)'"
    env = {"SSH_ORIGINAL_COMMAND": command}
    result = dispatch_request(config, "test-default", environ=env, is_terminal=False,
                              shell_handler=forbidden, sftp_handler=forbidden,
                              exec_handler=exec_handler)
    assert result == 23
    assert calls == [(config, "test-default", command, False)]


def test_exec_dispatch_keeps_exec_and_pty_semantics_separate(configured):
    _, config, _, _ = configured
    calls = []
    def exec_handler(c, name, *, command, pty, environ):
        calls.append((command, pty))
        return 0
    env = {"SSH_ORIGINAL_COMMAND": "stty size", "SSH_TTY": "/dev/pts/4"}
    assert dispatch_request(config, "test-default", environ=env, is_terminal=True,
                            exec_handler=exec_handler) == 0
    assert calls == [("stty size", True)]
