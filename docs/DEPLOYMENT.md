> SH-13 deployment note: the active listener path is now the unprivileged AsyncSSH channel gateway. The sshd/ForceCommand commands below describe the legacy rollback deployment and must not be used for the new SH-13 listener. For current install, service names, host-key permissions and enablement, follow CHANNEL_GATEWAY.md. Do not run both listeners on the same address and port.

# SH-07 systemd deployment

Code delivered; actual installation and service acceptance deferred to SH-09. The commands in the Debian example below describe the tmux managed-service layout; dtach managed mode uses transient systemd user services as described in the SH-12 section.

Use a dedicated non-root Linux runtime account with a POSIX-compatible login shell eligible for sshd public-key login (UsePAM no). Native sshd listeners run as root for authentication and privilege separation; the forced command, tmux and outbound SSH run as the runtime account. This is a trusted single-operator Hub.

Separate ssh-hub-backend.service (foreground tmux server) from ssh-hub-listener@SESSION.service (native sshd). Restarting a listener closes its frontend channels but should not kill the backend panes/recorders in the separate cgroup. Stopping the backend is destructive to live shells. No automatic command replay. Managed mode requires tmux -N to prevent clients accidentally spawning a server in the listener cgroup. Debian Bookworm stock 3.3a lacks -N; use a supported newer tmux build (check tmux -N -V), or manual mode with require_backend_service=false. Manual mode does not provide the same service isolation guarantee.

## Debian/Armbian example

As administrator install distro packages: sudo apt install git python3 python3-venv openssh-client openssh-server tmux dtach. Python >=3.11 and tmux -N support are required for managed mode. As the runtime user clone/pull the repository and run:

~~~bash
bash scripts/setup.sh
~~~

Edit ~/.config/ssh-hub-manager/config.toml: enable intended targets, fill host/user/identity_file/known_hosts, set hub.listen_hosts to one or more specific trusted LAN/VPN IPs (or retain the legacy hub.listen_host for one IP), hub.require_backend_service=true, and configure session listen_port. Install the Windows public key in authorized_keys and provision target keys and independently verified host keys. Do not commit these files.

~~~bash
bash scripts/check.sh --preflight
.venv/bin/ssh-hub deploy-render --user "$(id -un)" \
  --host-key /etc/ssh/ssh_host_ed25519_key --output ./deployment-local
~~~

The renderer requires a fresh output directory. Review every generated file before installing as trusted administrator; never install unreviewed user-supplied units. Run these commands from the repository as appropriate:

~~~bash
sudo install -d -m 755 /etc/ssh-hub-manager/listeners
sudo install -d -m 755 /run/sshd
sudo install -o root -g root -m 644 deployment-local/ssh-hub-backend.service /etc/systemd/system/
sudo install -o root -g root -m 644 deployment-local/ssh-hub-listener@.service /etc/systemd/system/
for f in deployment-local/listeners/*.conf; do
    sudo install -o root -g root -m 600 "$f" /etc/ssh-hub-manager/listeners/
    sudo /usr/sbin/sshd -t -f "/etc/ssh-hub-manager/listeners/$(basename "$f")" || break
done
sudo systemd-analyze verify /etc/systemd/system/ssh-hub-backend.service /etc/systemd/system/ssh-hub-listener@.service
sudo systemctl daemon-reload
sudo systemctl enable --now ssh-hub-backend.service
sudo systemctl enable --now ssh-hub-listener@n2830-default.service
~~~

Continue only after all checks pass. Enable other intended listener instances explicitly. For a different sshd path use deploy-render --sshd. Ensure distro OpenSSH/tmpfiles creates /run/sshd on boot. Do not alter existing port 22 or remove the system sshd runtime directory. Restrict session ports at the firewall to trusted Windows LAN/VPN addresses; no public forwarding. Verify Hub host key for [hub-address]:port independently from the target host keys.

## Operations

~~~bash
.venv/bin/ssh-hub session-status
.venv/bin/ssh-hub session-list
.venv/bin/ssh-hub session-open n2830-default
.venv/bin/ssh-hub session-archive n2830-default --no-clear
.venv/bin/ssh-hub session-close n2830-default
sudo systemctl status ssh-hub-backend.service ssh-hub-listener@n2830-default.service
sudo journalctl -u ssh-hub-listener@n2830-default.service -n 100
~~~

Close managed shells before changing backend paths or switching manual/managed modes. If a stale socket blocks startup, independently verify no server is running before removing only that socket. Regenerate in a fresh directory and reinstall changed listeners/units; explicitly disable obsolete instances. The renderer never starts/stops services or changes firewall rules. Session-status reports tmux presence, not downstream authentication health.

SH-09: verify native sshd -t, deployment, cgroup isolation, listener restart with unchanged remote PID, reboot/stop boundaries, logs, SFTP, firewall and permissions.

## Dtach managed mode (SH-12)

When `session_backend.type = "dtach"`, the deployment renderer does not create the shared `ssh-hub-backend.service`. Each dtach master and each transcript recorder runs as a separate transient systemd **user** service. Both are outside the system sshd listener's cgroup, so restarting a listener does not kill its persistent session or recorder.

Managed dtach mode requires dtach 0.9, `systemd-run`, `systemctl`, `loginctl`, `runuser`, an active systemd user manager, and user lingering for the Hub runtime account. Enable lingering once as administrator (replace the account with the configured runtime user):

~~~bash
sudo loginctl enable-linger ssh-hub
~~~

Run `.venv/bin/ssh-hub deploy-check` as the runtime account. The generated listener unit invokes `backend-ready` through `runuser --login -u ssh-hub`, so the preflight reaches the runtime account's user manager rather than root's. The runtime derives `XDG_RUNTIME_DIR` and the user bus address from its UID.

For a dtach bundle, install only `ssh-hub-listener-dtach@.service` and the selected generated listener config. There is no `ssh-hub-backend.service` to install or enable. The dtach-specific template is deliberately separate from the existing tmux `ssh-hub-listener@.service`, so a dtach test deployment does not replace or alter tmux listeners. Session masters and recorders are created lazily as transient user services when a session is first opened. Use a separate copy of the TOML config with the global backend set to dtach and an unused test listener port; the config contract does not mix tmux and dtach sessions in one file. Keep the existing tmux config and listener instances unchanged.

For example, if the test session is named `n2830-dtach-test`, install only its generated listener config and the dtach-specific template:

~~~bash
sudo install -o root -g root -m 644 deployment-local/ssh-hub-listener-dtach@.service /etc/systemd/system/
sudo install -o root -g root -m 600 deployment-local/listeners/n2830-dtach-test.conf /etc/ssh-hub-manager/listeners/
sudo /usr/sbin/sshd -t -f /etc/ssh-hub-manager/listeners/n2830-dtach-test.conf
sudo systemd-analyze verify /etc/systemd/system/ssh-hub-listener-dtach@.service
sudo systemctl daemon-reload
sudo systemctl enable --now ssh-hub-listener-dtach@n2830-dtach-test.service
~~~


Do not start `backend-serve` for dtach: it has no shared backend daemon. The listener preflight checks user-manager readiness; `deploy-check` also verifies lingering. Switching between tmux and dtach does not migrate or terminate sessions in the other backend. Close active sessions before changing the configured backend.
