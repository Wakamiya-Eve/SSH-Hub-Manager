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
