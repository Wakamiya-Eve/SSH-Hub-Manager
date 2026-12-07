"""Render a reviewable deployment bundle without installing system services."""
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .backends.tmux import TmuxBackend
from .gateway.listener import render_listener_config, _safe_path
from .gateway.shell import GatewayError


def backend_for_service(config):
    if config.session_backend.kind != "tmux" or not config.hub.require_backend_service:
        raise GatewayError("systemd requires tmux and hub.require_backend_service=true")
    return TmuxBackend(config.hub.state_dir, config.session_backend.command, require_running=True)


def wait_backend(config, *, timeout=15):
    backend = backend_for_service(config)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if backend.ready():
            return True
        time.sleep(0.2)
    return False


def check_service_dependencies(config):
    problems = []
    if not config.hub.require_backend_service or config.session_backend.kind != "tmux":
        problems.append("systemd requires tmux and hub.require_backend_service=true")
    for command in ("systemctl", "systemd-analyze", "ssh", "ssh-keygen", "ssh-add"):
        if not shutil.which(command):
            problems.append(f"missing {command}")
    if not (shutil.which("sshd") or Path("/usr/sbin/sshd").is_file()):
        problems.append("missing sshd")
    executable = shutil.which(config.session_backend.command)
    if not executable:
        problems.append("missing configured tmux")
    else:
        try:
            result = subprocess.run([executable, "-N", "-V"], stdin=subprocess.DEVNULL,
                                    capture_output=True, timeout=5, check=False)
            if result.returncode:
                problems.append("managed service requires tmux with -N support (e.g. 3.4+)")
        except (OSError, subprocess.SubprocessError):
            problems.append("cannot execute configured tmux")
    return tuple(problems)


def render_bundle(config, *, user, host_key, sshd_path="/usr/sbin/sshd", python_executable=None):
    if not config.hub.require_backend_service or config.session_backend.kind != "tmux":
        raise GatewayError("systemd requires tmux and hub.require_backend_service=true")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", user) or user == "root":
        raise GatewayError("deployment requires a non-root runtime account")
    python = _safe_path(python_executable or sys.executable)
    cfg = _safe_path(config.source_path)
    sshd = _safe_path(sshd_path)
    command = f"{python} -m ssh_hub_manager --config {cfg}"
    files = {
        "ssh-hub-backend.service": "\n".join([
            "[Unit]", "Description=SSH Hub persistent tmux server", "After=network.target",
            "", "[Service]", "Type=exec", f"User={user}", "UMask=0077",
            f"ExecStart={command} backend-serve", f"ExecStartPost={command} backend-ready",
            "KillMode=control-group", "TimeoutStartSec=30", "TimeoutStopSec=30",
            "Restart=no", "", "[Install]", "WantedBy=multi-user.target", "",
        ]),
        "ssh-hub-listener@.service": "\n".join([
            "[Unit]", "Description=SSH Hub listener %i",
            "Requires=ssh-hub-backend.service", "After=ssh-hub-backend.service network-online.target",
            "Wants=network-online.target", "", "[Service]", "Type=exec", "UMask=0077",
            f"ExecStartPre={sshd} -t -f /etc/ssh-hub-manager/listeners/%i.conf",
            f"ExecStart={sshd} -D -e -f /etc/ssh-hub-manager/listeners/%i.conf",
            "KillMode=control-group", "Restart=on-failure", "RestartSec=3",
            "", "[Install]", "WantedBy=multi-user.target", "",
        ]),
    }
    for name, session in sorted(config.sessions.items()):
        if session.listen_port is not None and config.targets[session.target].enabled:
            files[f"listeners/{name}.conf"] = render_listener_config(
                config, name, user=user, host_key=host_key, python_executable=python)
    if len(files) == 2:
        raise GatewayError("no enabled sessions with listener ports")
    return files


def write_bundle(directory, files):
    directory.mkdir(mode=0o700, exist_ok=False)
    for name, content in files.items():
        path = directory / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
