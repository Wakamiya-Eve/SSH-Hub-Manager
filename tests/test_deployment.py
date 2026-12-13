from dataclasses import replace
import subprocess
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
    assert set(files) == {"ssh-hub-backend.service", "ssh-hub-channel-gateway@.service", "enable-gateways.sh"}
    assert "User=hubuser" in files["ssh-hub-backend.service"]
    assert "backend-serve" in files["ssh-hub-backend.service"]
    assert "Requires=ssh-hub-backend.service" in files["ssh-hub-channel-gateway@.service"]
    assert "systemctl enable --now ssh-hub-channel-gateway@test-default.service" in files["enable-gateways.sh"]
    assert "gateway-check %i --host-key /etc/ssh/key" in files["ssh-hub-channel-gateway@.service"]
    assert "gateway-serve %i --host-key /etc/ssh/key" in files["ssh-hub-channel-gateway@.service"]
    output = tmp_path / "bundle"
    write_bundle(output, files)
    assert (output / "enable-gateways.sh").read_text() == files["enable-gateways.sh"]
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

def _dtach_managed(configured):
    config = managed(configured)
    path = config.source_path
    raw = path.read_text(encoding="utf-8")
    raw = raw.replace('type = "tmux"', 'type = "dtach"')
    raw = raw.replace('command = "tmux"', 'command = "dtach"')
    raw = raw.replace('backend = "tmux"', 'backend = "dtach"')
    path.write_text(raw, encoding="utf-8")
    return load_config(path)


def test_dtach_bundle_uses_one_gateway_and_independent_runtime_services(configured):
    config = _dtach_managed(configured)
    files = render_bundle(
        config,
        user="hubuser",
        host_key=Path("/etc/ssh/key"),
        python_executable="/opt/hub/bin/python",
    )
    assert "ssh-hub-backend.service" not in files
    assert "ssh-hub-gateway.service" in files
    assert "ssh-hub-channel-gateway@.service" not in files
    listener = files["ssh-hub-gateway.service"]
    assert "backend-ready" in listener
    assert "User=hubuser" in listener
    assert "Requires=ssh-hub-backend.service" not in listener
    assert "KillMode=control-group" in listener
    assert "systemctl enable --now ssh-hub-gateway.service" in files["enable-gateways.sh"]
    assert "%i" not in listener
    assert "gateway-serve-all --host-key /etc/ssh/key" in listener
    assert render_bundle(replace(config, sessions={}), user="hubuser",
                         host_key=Path("/etc/ssh/key"), python_executable="/opt/hub/bin/python") == files


def test_dtach_service_dependencies_require_user_manager_and_linger(
    configured, monkeypatch
):
    import ssh_hub_manager.deployment as deployment

    config = _dtach_managed(configured)
    monkeypatch.setattr(deployment.shutil, "which", lambda name: f"/usr/bin/{name}")

    def fake_run(command, **kwargs):
        if command[-1] == "--version":
            return subprocess.CompletedProcess(
                command, 0, "dtach - version 0.9\n", ""
            )
        if "show-environment" in command:
            return subprocess.CompletedProcess(command, 0, "PATH=/usr/bin\n", "")
        if "show-user" in command:
            return subprocess.CompletedProcess(command, 0, "yes\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(deployment.subprocess, "run", fake_run)
    assert deployment.check_service_dependencies(config) == ()
