from dataclasses import replace
from pathlib import Path
import pytest
from ssh_hub_manager.deployment import render_bundle, write_bundle
from ssh_hub_manager.gateway.shell import GatewayError
from ssh_hub_manager.config import load_config


def managed(configured):
    path, _, _, _ = configured
    raw = path.read_text().replace("[hub]", "[hub]\nrequire_backend_service = true")
    path.write_text(raw.replace("logging = true", "logging = true\nlisten_port = 2201"))
    return load_config(path)


def test_bundle_separates_backend_and_listener(configured, tmp_path):
    config = managed(configured)
    files = render_bundle(config, user="hubuser", host_key=Path("/etc/ssh/key"),
                          python_executable="/opt/hub/bin/python")
    assert set(files) == {"ssh-hub-backend.service", "ssh-hub-listener@.service", "listeners/test-default.conf"}
    assert "User=hubuser" in files["ssh-hub-backend.service"]
    assert "backend-serve" in files["ssh-hub-backend.service"]
    assert "Requires=ssh-hub-backend.service" in files["ssh-hub-listener@.service"]
    assert "Port 2201" in files["listeners/test-default.conf"]
    output = tmp_path / "bundle"
    write_bundle(output, files)
    assert (output / "listeners/test-default.conf").read_text() == files["listeners/test-default.conf"]
    with pytest.raises(FileExistsError):
        write_bundle(output, files)


def test_rejects_unmanaged_root_disabled(configured):
    _, config, _, _ = configured
    with pytest.raises(GatewayError, match="require_backend_service"):
        render_bundle(config, user="hubuser", host_key=Path("/etc/ssh/key"))
    config = managed(configured)
    with pytest.raises(GatewayError, match="non-root"):
        render_bundle(config, user="root", host_key=Path("/etc/ssh/key"))
    config = replace(config, targets={"test": replace(config.targets["test"], enabled=False)})
    with pytest.raises(GatewayError, match="no enabled sessions"):
        render_bundle(config, user="hubuser", host_key=Path("/etc/ssh/key"))
