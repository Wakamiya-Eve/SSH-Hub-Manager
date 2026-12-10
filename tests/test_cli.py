from __future__ import annotations

from pathlib import Path

from ssh_hub_manager.cli import main


def test_config_check_command(configured, capsys):
    path, _, _, _ = configured
    assert main(["--config", str(path), "config-check"]) == 0
    output = capsys.readouterr().out
    assert "configuration valid" in output
    assert "targets=1 enabled=1" in output


def test_targets_command_lists_alias_and_enabled_state(configured, capsys):
    path, _, _, _ = configured
    assert main(["--config", str(path), "targets"]) == 0
    assert "test" in capsys.readouterr().out


def test_preflight_unknown_alias_returns_usage_error(configured, capsys):
    path, _, _, _ = configured
    assert main(["--config", str(path), "preflight", "--target", "missing"]) == 2
    assert "Unknown target" in capsys.readouterr().err


def test_preflight_timeout_validation(configured, capsys):
    path, _, _, _ = configured
    assert main(["--config", str(path), "preflight", "--timeout", "0"]) == 2
    assert "between 1 and 120" in capsys.readouterr().err


def test_example_config_check_via_cli(capsys):
    example = Path(__file__).parents[1] / "config" / "ssh-hub.example.toml"
    assert main(["--config", str(example), "config-check"]) == 0
    assert "enabled=0" in capsys.readouterr().out

def _select_dtach_config(path):
    raw = path.read_text(encoding="utf-8")
    raw = raw.replace('type = "tmux"', 'type = "dtach"')
    raw = raw.replace('command = "tmux"', 'command = "dtach"')
    raw = raw.replace('backend = "tmux"', 'backend = "dtach"')
    path.write_text(raw, encoding="utf-8")


def test_dtach_archive_defaults_to_storage_only(configured, monkeypatch):
    import ssh_hub_manager.cli as cli

    path, _, _, _ = configured
    _select_dtach_config(path)
    calls = []

    class Coordinator:
        history = None

        def archive(self, name, spec, *, clear_history=True, clear_screen=False):
            calls.append((name, clear_history, clear_screen))
            return ()

    class Backend:
        coordinator = Coordinator()

    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: Backend())
    assert main(["--config", str(path), "session-archive", "test-default"]) == 0
    assert calls == [("test-default", False, False)]


def test_dtach_archive_rejects_clear_screen(configured, monkeypatch, capsys):
    import ssh_hub_manager.cli as cli

    path, _, _, _ = configured
    _select_dtach_config(path)

    class Coordinator:
        history = None

    class Backend:
        coordinator = Coordinator()

    monkeypatch.setattr(cli, "create_backend", lambda *args, **kwargs: Backend())
    assert main([
        "--config", str(path), "session-archive", "test-default", "--clear-screen"
    ]) == 1
    assert "no terminal scrollback" in capsys.readouterr().err


def test_gateway_check_command(configured, capsys):
    path, _, _, _ = configured
    authorized_keys = path.parent / "authorized_keys"
    authorized_keys.write_text("ssh-ed25519 AAAATEST windows\n", encoding="utf-8")
    authorized_keys.chmod(0o600)
    host_key = path.parent / "hub_host_key"
    host_key.write_text("test-only-private-key", encoding="utf-8")
    host_key.chmod(0o600)

    raw = path.read_text(encoding="utf-8")
    raw = raw.replace(
        'authorized_keys_file = "authorized_keys"',
        f'authorized_keys_file = "{authorized_keys}"',
    )
    raw = raw.replace("logging = true", "logging = true\nlisten_port = 2201")
    path.write_text(raw, encoding="utf-8")

    assert main([
        "--config", str(path), "gateway-check", "test-default",
        "--host-key", str(host_key),
    ]) == 0
    assert "native SSH channel gateway prerequisites" in capsys.readouterr().out


def test_core_commands_work_without_dashboard_extra(configured):
    import subprocess
    import sys

    # A fresh interpreter also catches accidental top-level web imports.
    code = """
import sys
for name in ('fastapi', 'uvicorn', 'pydantic'):
    sys.modules[name] = None
from ssh_hub_manager.cli import main
assert main(['--config', sys.argv[1], 'config-check']) == 0
assert main(['dashboard-serve']) == 2
"""
    result = subprocess.run([sys.executable, "-c", code, str(configured[0])],
                            cwd=Path(__file__).parents[1] / "src", capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert ".[dashboard]" in result.stderr
