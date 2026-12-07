from __future__ import annotations

from pathlib import Path

import pytest

from ssh_hub_manager.config import load_config


@pytest.fixture
def configured(tmp_path: Path):
    key = tmp_path / "id_ed25519"
    key.write_text("test-only-placeholder-private-key", encoding="utf-8")
    key.chmod(0o600)
    known_hosts = tmp_path / "known_hosts"
    known_hosts.write_text("test-host ssh-ed25519 AAAATEST\n", encoding="utf-8")
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        f'''[hub]\nlisten_host = "127.0.0.1"\nstate_dir = "state"\nlog_dir = "logs"\n\n'''
        f'''[client_auth]\nauthorized_keys_file = "authorized_keys"\n\n'''
        f'''[session_backend]\ntype = "tmux"\ncommand = "tmux"\n\n'''
        f'''[credentials]\nknown_hosts_file = "{known_hosts}"\nstrict_host_key_checking = true\n\n'''
        f'''[credentials.providers.hub_local]\ntype = "hub_local"\n\n'''
        f'''[targets.test]\nenabled = true\nhost = "192.0.2.10"\nuser = "tester"\nport = 22\n'''
        f'''credential_provider = "hub_local"\nidentity_file = "{key}"\nconnect_timeout = 4\n\n'''
        f'''[sessions.test-default]\ntarget = "test"\nbackend = "tmux"\nlogging = true\n''',
        encoding="utf-8",
    )
    return config_path, load_config(config_path), key, known_hosts
