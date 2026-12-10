from __future__ import annotations

from pathlib import Path

import pytest

from ssh_hub_manager.config import ConfigError, load_config


def test_example_config_loads_with_four_disabled_lab_targets():
    example = Path(__file__).parents[1] / "config" / "ssh-hub.example.toml"
    config = load_config(example)

    assert set(config.targets) == {"n2830", "qwrt", "gpu13", "gpu14"}
    assert all(not target.enabled for target in config.targets.values())
    assert config.credential_providers["hub_local"].kind == "hub_local"
    assert config.credential_providers["windows_agent"].kind == "forwarded_agent"
    assert config.sessions["n2830-default"].init_profile is None


def test_relative_paths_resolve_from_config_directory(configured):
    path, config, _, _ = configured
    assert config.hub.state_dir == (path.parent / "state").resolve()
    assert config.client_auth.authorized_keys_file == (path.parent / "authorized_keys").resolve()
    assert config.hub.listen_hosts == ()  # legacy listen_host remains supported


def test_invalid_port_is_rejected(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text(
        '''[targets.bad]\nhost = "192.0.2.1"\nuser = "tester"\nidentity_file = "key"\nport = 70000\n''',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="port"):
        load_config(path)


def test_enabled_target_cannot_use_placeholder_host(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text(
        '''[targets.bad]\nenabled = true\nhost = "CHANGE_ME"\nuser = "tester"\n''',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="placeholder"):
        load_config(path)


def test_unknown_keys_are_rejected(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text('''[hub]\nunknown_setting = true\n''', encoding="utf-8")
    with pytest.raises(ConfigError, match="Unknown key"):
        load_config(path)


def test_session_must_reference_existing_target(configured, tmp_path):
    path, _, _, _ = configured
    content = path.read_text(encoding="utf-8") + '\n[sessions.invalid]\ntarget = "missing"\n'
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match="unknown target"):
        load_config(path)


def test_invalid_environment_variable_name_is_rejected(tmp_path):
    path = tmp_path / "bad.toml"
    path.write_text(
        '''[init_profiles.bad.environment]\n"NOT-VALID" = "x"\n''',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="environment"):
        load_config(path)


def test_enabled_hub_local_target_requires_explicit_identity_file(tmp_path):
    path = tmp_path / "missing-key.toml"
    path.write_text(
        """[targets.bad]\nenabled = true\nhost = \"192.0.2.10\"\nuser = \"tester\"\n""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="identity_file is required"):
        load_config(path)

def test_dtach_backend_is_accepted_and_must_match_session_backend(configured):
    path, _, _, _ = configured
    content = path.read_text(encoding="utf-8")
    content = content.replace('type = "tmux"', 'type = "dtach"')
    content = content.replace('backend = "tmux"', 'backend = "dtach"')
    path.write_text(content, encoding="utf-8")
    config = load_config(path)
    assert config.session_backend.kind == "dtach"
    assert config.sessions["test-default"].backend == "dtach"


def test_unknown_session_backend_is_rejected(configured):
    path, _, _, _ = configured
    content = path.read_text(encoding="utf-8").replace('type = "tmux"', 'type = "screen"')
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match="tmux.*dtach"):
        load_config(path)


def test_multiple_hub_listener_addresses_are_loaded(configured):
    path, _, _, _ = configured
    raw = path.read_text(encoding="utf-8").replace(
        'listen_host = "127.0.0.1"',
        'listen_hosts = ["192.168.7.21", "10.144.144.4"]',
    )
    path.write_text(raw, encoding="utf-8")
    config = load_config(path)
    assert config.hub.listen_host == "192.168.7.21"
    assert config.hub.listen_hosts == ("192.168.7.21", "10.144.144.4")


@pytest.mark.parametrize(
    "value,match",
    [
        ("[]", "non-empty array"),
        ('["0.0.0.0"]', "specific unicast"),
        ('["192.168.7.21", "192.168.7.21"]', "duplicate"),
        ('["not-an-ip"]', "explicit IP"),
    ],
)
def test_invalid_hub_listener_addresses_are_rejected(tmp_path, value, match):
    path = tmp_path / "bad-listeners.toml"
    path.write_text(f"[hub]\nlisten_hosts = {value}\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=match):
        load_config(path)


def test_hub_rejects_ambiguous_legacy_and_multi_address_settings(tmp_path):
    path = tmp_path / "ambiguous-listeners.toml"
    path.write_text(
        '[hub]\nlisten_host = "127.0.0.1"\n'
        'listen_hosts = ["192.168.7.21", "10.144.144.4"]\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="either listen_host or listen_hosts"):
        load_config(path)
