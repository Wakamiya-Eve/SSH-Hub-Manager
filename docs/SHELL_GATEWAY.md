Note (SH-13): the native SSH channel gateway now handles the frontend SSH transport and session-channel dispatch. The sshd ForceCommand instructions below describe the legacy listener retained for rollback; use CHANNEL_GATEWAY.md for the new deployment path.

# SH-04 shell gateway (manual deployment reference)

Status: code delivered; actual OpenSSH and Windows integration acceptance remains pending. SH-05 adds SFTP, SH-10 forwards generic SSH exec requests, SH-11 decouples runtime/transcript services, and SH-12 adds DtachBackend. See SFTP_GATEWAY.md and DTACH_BACKEND.md.

## Setup boundary

Install OpenSSH client/server, Python 3.11+, and the selected persistence backend (tmux or dtach 0.9) on the Linux Hub. Use a dedicated non-root Hub runtime account with a POSIX-compatible login shell and an account status eligible for sshd login (the generated listener uses UsePAM no; locked accounts may be rejected). Password authentication remains disabled. Install the package in that account's venv and provision the Hub-local outbound credentials and independently verified known_hosts per SH-02. Install only trusted Windows public keys in the configured authorized_keys file; satisfy sshd StrictModes for the file and its directories. All authorized keys for this initial single-operator Hub can access all configured listeners.

No root process reads the operator TOML as root. The CLI renders an sshd config as the runtime user; a trusted administrator reviews and installs it as a root-owned config, and starts the native sshd listener. Use an actual Hub IP on a trusted LAN/VPN, not 0.0.0.0 or ::. Loopback is the safe example default; an explicit LAN/VPN IP is needed for Windows access. Do not expose the ports publicly. The normal system sshd and its port 22 remain unchanged.

## Example

A session listener is optional; without it the session is available only via the local session-open CLI.

~~~toml
[hub]
listen_host = "127.0.0.1"

[sessions.n2830-default]
target = "n2830"
listen_port = 2201
init_profile = "none"

[sessions.n2830-workspace]
target = "n2830"
listen_port = 2202
init_profile = "workspace"

[init_profiles.workspace]
cwd = "~/workspace"
commands = ["source .venv/bin/activate"]
environment = { WORK_MODE = "dev" }
~~~

Set actual target fields and enable the target first. As the Hub runtime account, render a listener with the actual host key path (use an existing trusted Hub host key, or explicitly provision a dedicated one as administrator):

~~~bash
ssh-hub --config "$HOME/.config/ssh-hub-manager/config.toml" \
  gateway-config n2830-workspace --user "$(id -un)" \
  --host-key /etc/ssh/ssh_host_ed25519_key > /tmp/ssh-hub-n2830-workspace.conf
~~~

Review the generated file before installing it. As trusted administrator, install and validate it, then run the listener in the foreground:

~~~bash
sudo install -o root -g root -m 600 /tmp/ssh-hub-n2830-workspace.conf \
  /etc/ssh/ssh-hub-n2830-workspace.conf
sudo /usr/sbin/sshd -t -f /etc/ssh/ssh-hub-n2830-workspace.conf
sudo /usr/sbin/sshd -D -e -f /etc/ssh/ssh-hub-n2830-workspace.conf
~~~

Use distro-specific sshd prerequisites if required (e.g. /run/sshd). The generated listener uses absolute ASCII-safe paths without spaces and an explicitly named non-root account. Run the listener setup separately for each port. SH-07 will cover service installation and lifetime. The root sshd handles the SSH protocol only; its forced command runs under the configured runtime user. The Windows client must verify the Hub host key for its endpoint; it does not authenticate the downstream target host key directly.

From Windows, connect using the Hub's address, logical session port and runtime account, with the appropriate Windows-to-Hub key:

~~~powershell
ssh -p 2202 HUB_RUNTIME_USER@HUB_ADDRESS
~~~

A normal interactive connection attaches to the configured persistent session. Closing the SSH client detaches its client; the Hub-owned backend and downstream SSH process are intended to remain alive. Explicitly exiting the target shell ends that session. Multiple clients share terminal input/output. To isolate work, configure distinct sessions/ports.

SH-11 moves create-once/attach orchestration into SessionCoordinator. SH-12 adds DtachBackend alongside TmuxBackend. With dtach selected, the client PTY is passed through without tmux terminal emulation or Hub-side scrollback; MobaXterm owns its local scrollback. Multiple clients share one PTY size, controlled by the most recent attach/resize. See SESSION_RUNTIME.md and DTACH_BACKEND.md for the backend contract and acceptance requirements.

## Initialization

No init_profile (or "none") uses the target's native interactive shell, including ash on OpenWrt. A configured profile requires remote Bash, mktemp and a POSIX-compatible login shell. The profile uses a private temporary rcfile read by the actual interactive Bash process, sources ~/.bashrc first, sets cwd, exports literal environment values, then executes trusted commands in order. Commands are not client input. A failing cd or nonzero final status of an initialization command exits rather than silently continuing. Environment values are literal, not shell expansions; use explicit commands to expand $HOME. Cwd supports ~ and ~/ prefixes. Do not put secrets in profile commands or environment values: the generated initialization command may be visible in process arguments. Existing sessions retain their live environment without rerunning the profile.

Close a managed session before changing its target, credentials, backend or profile. Existing sessions are not automatically migrated/rebound on config edits. A changed endpoint port requires a listener config regeneration and restart. The Hub-to-target disconnect or a Hub reboot loses the live shell; a new explicit open may create another shell, never replay the last command.

## Local administration

~~~bash
ssh-hub session-list
ssh-hub session-detach n2830-workspace
ssh-hub session-close n2830-workspace
~~~

These commands operate on the currently configured backend. Tmux disables its client prefix and default root/prefix keybindings so the SSH frontend cannot invoke a Hub-local shell through tmux shortcuts. Use the local CLI for detach/close; normal Windows disconnect also detaches. Tmux history is bounded to 10000 lines; dtach has no Hub-side scrollback. SH-06 adds transcript logging/rotation (see LOGGING.md). An existing unmanaged tmux server is refused for attachment; close its sessions locally before starting the updated gateway.

## Deferred acceptance

Validate sshd -t and key-only authentication, client PTY resize and disconnect/reattach, remote shell PID/cwd/environment unchanged, explicit close and reconnect, multiple client behavior, and successful PTY and non-PTY Exec forwarding, and negative tests for forwarding. Verify SFTP separately per SH-05. Do not mark this complete for MobaXterm until its left-side SFTP browser passes SH-09 end-to-end acceptance.
