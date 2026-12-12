# SH-13 native SSH channel gateway

Status: implementation delivered on the SH-12 branch; N2830 pytest and live Windows/MobaXterm acceptance are pending.

## Purpose

SH-13 replaces the limited sshd + ForceCommand request surface with an AsyncSSH protocol gateway. The Hub still terminates the frontend SSH transport and authenticates the Windows client with the Hub's own host key and authorized_keys. It then maps SSH application-layer requests to the configured target.

This is not TCP passthrough and does not preserve the target's host key on the frontend connection. The client sees the Hub host key. The Hub opens a separate, independently authenticated SSH connection to the target.

The protocol gateway is independent of the persistence backend. It does not select tmux or dtach, own a persistent PTY, record terminal output, or change transcript policy. Those responsibilities remain in SessionCoordinator, SessionRuntime and TranscriptService.

## Channel mapping

| Frontend SSH request | Hub behavior | Target-side behavior |
|---|---|---|
| session + shell + PTY | Fixed gateway dispatcher attaches to the existing persistent session | Existing downstream OpenSSH shell remains owned by the selected SessionRuntime |
| session + exec | Forward the command string, PTY request, terminal modes, stdin and channel controls | Dedicated AsyncSSH target session for ordinary Exec. Exec with an allocated X11 display retains OpenSSH `-X`. Empty commands and reserved dispatcher verbs keep their existing handlers |
| session + subsystem "sftp" | Binary-clean, non-PTY dispatcher path | Existing SH-05 OpenSSH SFTP subsystem relay |
| Legacy SCP exec (scp -O) | Forward as ordinary Exec | Target's own scp implementation |
| Modern SCP | SFTP subsystem | Target's SFTP subsystem |
| direct-tcpip | Return the target-side SSH connection as the channel tunnel | Target resolves and connects to the requested destination |
| tcpip-forward / forwarded-tcpip | Ask the target to create the remote listener, then forward accepted connections back to the frontend client | Target's sshd applies its own remote-forwarding policy |
| direct-streamlocal@openssh.com | Tunnel the channel over the target SSH connection | Target opens the requested Unix-domain socket |
| streamlocal-forward@openssh.com | Ask the target to listen on the requested Unix socket and forward accepted channels back | Target's sshd applies its own StreamLocal policy |
| X11 | AsyncSSH creates the frontend X11 proxy and Xauthority entry; downstream OpenSSH uses -X | Target X11 channels return through the Hub proxy to the frontend client |
| Agent request | AsyncSSH exposes the frontend agent socket; the existing forwarded_agent provider may use it for Hub-to-target authentication | The agent is not forwarded a second time from the target to another SSH endpoint |

## PTY attribute propagation contract

The frontend SSH PTY request is a set of related attributes, not just a request
to allocate a terminal device. Preserve each attribute across the Gateway,
persistent Runtime and downstream SSH boundary:

| Frontend PTY attribute | Gateway handling | Downstream behavior |
|---|---|---|
| Terminal type (`TERM`) | `pty_requested(term_type, ...)` stores the client's exact terminal type; the PTY child environment exports it as `TERM`. | Managed dtach sessions explicitly pass the caller's `TERM` through the transient systemd user service with `systemd-run --setenv=TERM`; downstream OpenSSH then uses it for the target PTY request. Never hard-code `xterm` or use a stale user-manager value. |
| Character and pixel dimensions (`term_size`) | The initial dimensions are applied to the Hub PTY with `TIOCSWINSZ`; later SSH window-change requests update that PTY. | Dtach's `-r winch` attach mode propagates the selected PTY size and SIGWINCH to the foreground process. |
| Terminal modes (`term_modes`) | The modes received in the PTY request are applied to the Hub PTY slave before the dispatcher starts. | The downstream interactive process runs through that PTY; mode handling must remain consistent with the frontend request. |
| Input data and control sequences | AsyncSSH channel data is queued and written to the PTY; the Gateway does not split pasted text into shell commands or interpret terminal escape sequences. | Bracketed-paste markers and other terminal control bytes remain part of the terminal input stream and are handled by the terminal application/line discipline. |

This contract applies independently of the selected persistence backend. A
change to systemd service launch, dtach attach, PTY setup or channel input must
not preserve window dimensions while silently dropping the terminal type or
other PTY attributes.

ssh -L, ssh -D, ssh -W and ProxyJump-style direct channels use direct-tcpip. Dynamic SOCKS is therefore handled by the same channel mapping; there is no separate SOCKS server in the Hub.

## Authorization and trust

- Frontend authentication is public-key-only. The configured Hub host key and frontend authorized_keys are independent of target credentials.
- AsyncSSH enforces frontend authorized-key restrictions such as no-port-forwarding, no-agent-forwarding, no-X11-forwarding, no-pty and permitopen.
- AsyncSSH exposes permitlisten as a generic key option; SH-13 checks it before creating target-side remote listeners. The OpenSSH restrict key option is also honored: it suppresses PTY, TCP/StreamLocal forwarding, agent/X11 exposure, and use of any previously registered forwarded-agent socket. Session-level forced-command key/certificate options are rejected rather than allowed to bypass the fixed dispatcher.
- The target connection uses the configured credential provider and the managed known_hosts file. Host-key checking remains strict; no automatic acceptance or update is performed.
- Direct and remote forwarding are not silently redirected to Hub-local destinations. Destination DNS/TCP and remote listener creation are performed by the configured target SSH server, so target-side AllowTcpForwarding, PermitOpen, PermitListen, AllowStreamLocalForwarding and account policy remain authoritative.
- The Hub does not grant TUN/TAP devices or arbitrary local command execution. TUN/TAP (ssh -w) remains unsupported because it requires a separate privileged network-device and routing design.

## Multiple local listener addresses

A Hub can expose one configured Session through multiple explicit local IP
addresses while keeping a single Gateway process and one port per Session:

~~~toml
[hub]
listen_hosts = ["192.168.7.21", "10.144.144.4"]
~~~

The gateway creates one listening socket per address, using the same
`Session.listen_port`, host key, authorized_keys policy and configured Session.
All addresses must already be assigned to the Hub host when the service starts.
If any bind fails, listeners already opened by that process are closed and the
service exits instead of running with only a subset of the configured
addresses. The legacy `listen_host` string remains supported for existing
single-address configurations; do not configure both keys.

The local destination address is not part of SH-15 Runtime identity. Each
listener creates a Gateway server for the same configured Session, and the
Runtime name is derived from that configured Session plus the SSH username's
Session ID. Therefore `ssh-hub+<id>` connecting through either address resumes
the same Runtime. The bare `ssh-hub` username still creates a new Runtime for
each separate SSH transport, regardless of which address it reaches. Different
configured Session names remain separate Runtime namespaces.

## Connection and lifecycle behavior

- One inbound SSH transport can carry multiple session and forwarding channels. AsyncSSH owns channel framing, SSH window flow control and channel request parsing.
- The target-side SSH connection for forwarding channels is created lazily and cached for the lifetime of that inbound frontend connection.
- When the frontend transport closes, the target connection and any target-side remote listeners are closed. If the target-side forwarding transport dies unexpectedly, the gateway closes the frontend transport rather than leaving remote-forward state appearing healthy. A persistent shell is not terminated: the session runtime remains the PTY owner and a later frontend connection can attach again.
- SFTP and Exec remain one-shot channels and do not create or attach a persistent session.
- Ordinary Exec forwards SSH signals, PTY window changes and timed BREAK requests on the target command's own channel. SSH EOF half-closes stdin, including for PTY Exec. Output and exit-status or exit-signal can still return. A forwarded BREAK acknowledges dispatch only. Target support determines its effect.
- A persistent Shell forwards control bytes to its terminal. SSH EOF or channel loss detaches the frontend. Its local attach PTY receives window changes through the kernel. Shell, SFTP and legacy dispatcher paths ignore explicit SSH signals and decline BREAK because they have no downstream control handle.
- The existing forwarded-agent reference remains a session-scoped credential-provider facility. No private key is copied to the Hub.

## Deliberate compatibility boundaries

- X11 is forwarded as untrusted -X. The SSH X11 request does not expose the original client's -X versus -Y trust preference to this gateway, so trusted -Y semantics are not claimed.
- X11 in a persistent shell is tied to the frontend connection which created that shell's downstream SSH process. After that frontend connection closes, the X11 display is no longer usable in the persistent shell; a later reattach does not silently replace the shell's environment.
- The forwarded agent is used for Hub-to-target authentication under the existing SH-08 provider contract. It is not exposed onward inside the target shell.
- TUN/TAP forwarding, GSSAPI, password authentication, arbitrary subsystems, and Hub-local arbitrary Exec are not enabled.
- The legacy gateway-config command still renders an sshd ForceCommand listener for rollback. That legacy listener does not implement SH-13 forwarding semantics. Do not run it on the same address/port as gateway-serve.

## Deployment

The project now depends on AsyncSSH 2.24+ and below 3. Install/update the package in the Hub runtime virtual environment so the dependency is present:

~~~bash
python -m pip install -e .
python -m ssh_hub_manager --config /path/to/config.toml env-check
~~~

Create a dedicated Hub host key readable only by the non-root Hub runtime account, for example:

~~~bash
ssh-keygen -t ed25519 -f /home/ssh-hub/.ssh/ssh_hub_host_ed25519 -N ''
chmod 600 /home/ssh-hub/.ssh/ssh_hub_host_ed25519
~~~

Provision its public key in Windows known_hosts for the configured Hub endpoint. This host key is distinct from the target's host key in the Hub-managed known_hosts file.

Manual foreground start:

~~~bash
python -m ssh_hub_manager --config /path/to/config.toml gateway-check SESSION --host-key /path/to/ssh_hub_host_ed25519
python -m ssh_hub_manager --config /path/to/config.toml gateway-serve SESSION --host-key /path/to/ssh_hub_host_ed25519
~~~

Managed systemd deployment:

~~~bash
python -m ssh_hub_manager --config /path/to/config.toml deploy-render --user ssh-hub --host-key /path/to/ssh_hub_host_ed25519 --output /tmp/ssh-hub-deploy
~~~

Install the generated unit files, reload systemd, then run enable-gateways.sh as an administrator. For a tmux deployment, install both the backend unit and channel-gateway template; for dtach, install the dtach channel-gateway template. The generated gateway unit runs as the non-root Hub account. The old system SSH service on port 22 is not modified.

~~~bash
sudo install -o root -g root -m 644 /tmp/ssh-hub-deploy/ssh-hub-channel-gateway@.service /etc/systemd/system/
# For tmux only:
sudo install -o root -g root -m 644 /tmp/ssh-hub-deploy/ssh-hub-backend.service /etc/systemd/system/
# For dtach instead, install ssh-hub-channel-gateway-dtach@.service.
sudo systemctl daemon-reload
sudo bash /tmp/ssh-hub-deploy/enable-gateways.sh
~~~

Use a separate test config and port for first acceptance. Do not start the AsyncSSH gateway on a port still owned by the legacy sshd listener.

## SH-13 code-level validation

The test suite must cover:

- AsyncSSH dependency and gateway preflight validation;
- target connection options for Hub-local and forwarded-agent credentials, strict known_hosts and no ambient SSH config;
- frontend authorized-key restrictions, including permitlisten;
- direct TCP and StreamLocal channel tunneling;
- remote TCP and StreamLocal listener creation and forwarding back to the frontend client;
- byte-preserving stream bridging, EOF and connection cleanup;
- shell/Exec/SFTP dispatch, exact Exec command, PTY/non-PTY selection, terminal resize, signals and channel disconnect;
- X11 proxy environment and -X propagation;
- unchanged SH-05/SH-10/SH-11/SH-12 regression behavior.

## N2830 and Windows acceptance

After pulling the SH-13 commit:

1. Install the updated package dependencies and run env-check.
2. Run the new channel-gateway tests, the existing gateway/transport/deployment tests, and the full pytest suite.
3. Render and inspect the new systemd bundle. Validate that the AsyncSSH gateway runs as ssh-hub, while the existing backend and recorder services remain outside its cgroup.
4. Start the gateway on a separate test port before replacing the existing listener. Verify the Hub host key from Windows.
5. Test Windows OpenSSH and MobaXterm shell attach/reconnect, target-native SFTP listing/upload/download/rename/delete, Exec, modern and legacy SCP, -L, -R, -D, -W, StreamLocal forwarding, X11 where a usable X server exists, and concurrent channels.
6. Confirm target-side restrictions remain effective, unknown/changed target host keys fail closed, closing SFTP does not interrupt the persistent shell, and closing the frontend SSH transport closes forwarding channels without terminating the persistent session.
7. Only switch the production listener after the new gateway passes the live matrix. The previous sshd ForceCommand listener remains the rollback path until then.
