"""Render a reviewable deployment bundle without installing system services."""

import os
import pwd
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .backends import create_backend
from .gateway.listener import render_listener_config, _safe_path
from .gateway.shell import GatewayError


def backend_for_service(config):
    if not config.hub.require_backend_service:
        raise GatewayError("systemd deployment requires hub.require_backend_service=true")
    return create_backend(config.session_backend, config.hub.state_dir, require_running=True)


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
    if not config.hub.require_backend_service:
        problems.append("systemd deployment requires hub.require_backend_service=true")

    commands = ["systemctl", "systemd-analyze", "ssh", "ssh-keygen", "ssh-add"]
    if config.session_backend.kind == "dtach":
        commands.extend(["systemd-run", "loginctl", "runuser"])
    for command in commands:
        if not shutil.which(command):
            problems.append(f"missing {command}")
    if not (shutil.which("sshd") or Path("/usr/sbin/sshd").is_file()):
        problems.append("missing sshd")

    executable = shutil.which(config.session_backend.command)
    if not executable:
        problems.append(f"missing configured {config.session_backend.kind}: {config.session_backend.command}")
        return tuple(problems)

    if config.session_backend.kind == "tmux":
        try:
            result = subprocess.run(
                [executable, "-N", "-V"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if result.returncode:
                problems.append("managed service requires tmux with -N support (e.g. 3.4+)")
        except (OSError, subprocess.SubprocessError):
            problems.append("cannot execute configured tmux")
    elif config.session_backend.kind == "dtach":
        try:
            result = subprocess.run(
                [executable, "--version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            version = (result.stdout or "") + (result.stderr or "")
            if result.returncode or "dtach - version 0.9" not in version:
                problems.append("dtach 0.9 is required for the supported PTY output observer protocol")
        except (OSError, subprocess.SubprocessError):
            problems.append("cannot execute configured dtach")

        user = pwd.getpwuid(os.getuid()).pw_name
        runtime_dir = f"/run/user/{os.getuid()}"
        env = {
            **os.environ,
            "XDG_RUNTIME_DIR": runtime_dir,
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime_dir}/bus",
        }
        systemctl = shutil.which("systemctl")
        loginctl = shutil.which("loginctl")
        if systemctl:
            try:
                manager = subprocess.run(
                    [systemctl, "--user", "show-environment"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if manager.returncode:
                    problems.append("dtach managed mode requires an active systemd user manager")
            except (OSError, subprocess.SubprocessError):
                problems.append("cannot access the systemd user manager")
        if loginctl:
            try:
                linger = subprocess.run(
                    [loginctl, "show-user", user, "-p", "Linger", "--value"],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if linger.returncode or (linger.stdout or "").strip().lower() != "yes":
                    problems.append(
                        f"enable user lingering for {user} (loginctl enable-linger {user})"
                    )
            except (OSError, subprocess.SubprocessError):
                problems.append("cannot verify systemd user lingering")

    else:
        problems.append(f"unsupported session backend: {config.session_backend.kind}")
    return tuple(problems)


def render_bundle(config, *, user, host_key, sshd_path="/usr/sbin/sshd", python_executable=None):
    if not config.hub.require_backend_service:
        raise GatewayError("systemd deployment requires hub.require_backend_service=true")
    if config.session_backend.kind not in {"tmux", "dtach"}:
        raise GatewayError(f"unsupported session backend: {config.session_backend.kind}")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", user) or user == "root":
        raise GatewayError("deployment requires a non-root runtime account")

    python = _safe_path(python_executable or sys.executable)
    cfg = _safe_path(config.source_path)
    sshd = _safe_path(sshd_path)
    command = f"{python} -m ssh_hub_manager --config {cfg}"

    files = {}
    if config.session_backend.kind == "tmux":
        files["ssh-hub-backend.service"] = "\n".join([
            "[Unit]", "Description=SSH Hub persistent tmux server", "After=network.target",
            "", "[Service]", "Type=exec", f"User={user}", "UMask=0077",
            f"ExecStart={command} backend-serve", f"ExecStartPost={command} backend-ready",
            "KillMode=control-group", "TimeoutStartSec=30", "TimeoutStopSec=30",
            "Restart=no", "", "[Install]", "WantedBy=multi-user.target", "",
        ])
        unit_dependency = [
            "Requires=ssh-hub-backend.service",
            "After=ssh-hub-backend.service network-online.target",
        ]
        service_environment = []
        backend_preflight = []
    else:
        # Each dtach master and its recorder are independent transient user
        # services, outside the sshd listener's system-service cgroup.
        unit_dependency = ["After=network-online.target"]
        service_environment = []
        runuser = _safe_path(shutil.which("runuser") or "/usr/sbin/runuser")
        backend_preflight = [f"ExecStartPre={runuser} --login -u {user} -- {command} backend-ready"]

    listener_lines = [
        "[Unit]", "Description=SSH Hub listener %i",
        *unit_dependency,
        "Wants=network-online.target",
        "",
        "[Service]", "Type=exec", "UMask=0077",
        *service_environment,
        *backend_preflight,
        f"ExecStartPre={sshd} -t -f /etc/ssh-hub-manager/listeners/%i.conf",
        f"ExecStart={sshd} -D -e -f /etc/ssh-hub-manager/listeners/%i.conf",
        "KillMode=control-group", "Restart=on-failure", "RestartSec=3",
        "", "[Install]", "WantedBy=multi-user.target", "",
    ]
    listener_unit = (
        "ssh-hub-listener@.service"
        if config.session_backend.kind == "tmux"
        else "ssh-hub-listener-dtach@.service"
    )
    files[listener_unit] = "\n".join(listener_lines)

    listener_count = 0
    for name, session in sorted(config.sessions.items()):
        if session.listen_port is not None and config.targets[session.target].enabled:
            files[f"listeners/{name}.conf"] = render_listener_config(
                config, name, user=user, host_key=host_key, python_executable=python)
            listener_count += 1
    if listener_count == 0:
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
