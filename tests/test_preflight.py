from __future__ import annotations

import subprocess

from ssh_hub_manager.config import load_config
from ssh_hub_manager.preflight import preflight_target, preflight_targets


def test_preflight_builds_noninteractive_strict_ssh_command(configured):
    _, config, _, _ = configured
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    result = preflight_target(
        config.targets["test"], config, which=lambda name: "/usr/bin/ssh", run=fake_run
    )

    assert result.status == "connected"
    command = captured["command"]
    assert "-F" in command
    assert "-T" in command
    assert "BatchMode=yes" in command
    assert "StrictHostKeyChecking=yes" in command
    assert "PreferredAuthentications=publickey" in command
    assert "-i" in command
    assert "IdentityAgent=none" in command
    assert command[-2:] == ["tester@192.0.2.10", "true"]
    assert captured["kwargs"]["timeout"] == 9


def test_preflight_returns_target_stderr_on_auth_or_hostkey_failure(configured):
    _, config, _, _ = configured

    def fake_run(command, **kwargs):
        return subprocess.CompletedProcess(command, 255, stdout="", stderr="Permission denied (publickey).")

    result = preflight_target(
        config.targets["test"], config, which=lambda name: "/usr/bin/ssh", run=fake_run
    )
    assert result.status == "failed"
    assert "Permission denied" in result.detail
    assert result.returncode == 255


def test_preflight_rejects_private_key_with_open_permissions(configured):
    _, config, key, _ = configured
    key.chmod(0o644)
    result = preflight_target(config.targets["test"], config, which=lambda name: "/usr/bin/ssh")
    assert result.status == "failed"
    assert "chmod 600" in result.detail


def test_preflight_requires_known_hosts_when_strict(configured, tmp_path):
    _, config, _, known_hosts = configured
    known_hosts.unlink()
    result = preflight_target(config.targets["test"], config, which=lambda name: "/usr/bin/ssh")
    assert result.status == "failed"
    assert "known_hosts file not found" in result.detail


def test_preflight_skips_disabled_targets(configured):
    _, config, _, _ = configured
    disabled = config.targets["test"]
    from dataclasses import replace
    disabled = replace(disabled, enabled=False)
    result = preflight_target(disabled, config)
    assert result.status == "skipped"


def test_preflight_reports_missing_forwarded_agent(configured, tmp_path, monkeypatch):
    monkeypatch.delenv("SSH_AUTH_SOCK", raising=False)
    path, _, key, known_hosts = configured
    text = path.read_text(encoding="utf-8")
    text = text.replace('credential_provider = "hub_local"', 'credential_provider = "windows_agent"')
    text += '\n[credentials.providers.windows_agent]\ntype = "forwarded_agent"\n'
    path.write_text(text, encoding="utf-8")
    config = load_config(path)
    result = preflight_target(config.targets["test"], config)
    assert result.status == "failed"
    assert "no SSH_AUTH_SOCK" in result.detail


def test_preflight_unknown_target_alias_is_rejected(configured):
    _, config, _, _ = configured
    import pytest
    with pytest.raises(ValueError, match="Unknown target"):
        preflight_targets(config, target_name="does-not-exist")


def test_preflight_reports_ssh_process_timeout(configured):
    _, config, _, _ = configured

    def timeout_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs.get("timeout", 1))

    result = preflight_target(
        config.targets["test"], config, which=lambda name: "/usr/bin/ssh", run=timeout_run
    )
    assert result.status == "failed"
    assert "timed out" in result.detail


def test_preflight_reports_missing_openssh_client(configured):
    _, config, _, _ = configured
    result = preflight_target(config.targets["test"], config, which=lambda name: None)
    assert result.status == "failed"
    assert "not found" in result.detail
