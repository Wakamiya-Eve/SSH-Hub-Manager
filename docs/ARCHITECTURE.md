# Architecture

## 1. System boundary

SSH Hub Manager runs on a Linux host that is expected to remain online. A Windows client (initially MobaXterm) connects to a logical endpoint on that Hub. The endpoint identifies one configured target.

The Hub terminates the client SSH transport and creates a separate outbound SSH transport to the real target. The client therefore trusts the Hub's SSH host key; the Hub verifies the target's host key independently.

This is not transparent TCP forwarding. It is an SSH application-layer gateway that presents a target-specific logical endpoint.

## 2. Two independent channel paths

### Interactive shell

SH-04 uses one dedicated native OpenSSH sshd listener per configured session port. The listener enforces public-key authentication and invokes the fixed gateway-dispatch command as a non-root runtime account. The dispatcher accepts an interactive PTY shell, an exact non-PTY SFTP marker, an exact agent-refresh command on agent-enabled endpoints, or a generic SSH exec request. Exec commands are forwarded unchanged to the configured target and are never evaluated on the Hub. tmux is isolated in a private socket and client keybindings which expose local commands are disabled. SH-05 enables SFTP on the same endpoint.

1. Client authenticates to the Hub endpoint.
2. Gateway accepts PTY and shell requests.
3. Gateway selects the configured session backend and target profile.
4. On first use, the backend creates a persistent session on the Hub and starts an outbound SSH PTY to the target.
5. The client is attached to that persistent session.
6. If the client disconnects, the backend session and outbound SSH process remain alive.
7. A later client reattaches to the same session.

The Hub-side persistence is what survives Windows sleep/shutdown. The remote target itself does not need tmux for this mode.

### Exec request

An SSH exec request is a one-shot target operation, not a persistent Session. The dispatcher passes the exact SSH_ORIGINAL_COMMAND string as one downstream OpenSSH command argument. No Hub-local shell, command parser, allowlist or SessionBackend is involved. The downstream target login shell interprets the command. Replacing the dispatcher with OpenSSH preserves the inbound channel's stdin/stdout/stderr, EOF, backpressure and exit status. If sshd allocated an inbound PTY (SSH_TTY is present), the downstream client requests a PTY; otherwise it uses a non-PTY channel. Exact reserved SFTP and agent-refresh markers continue to be dispatched before generic Exec.

### SFTP subsystem

1. Client requests the SFTP subsystem on the same logical endpoint.
2. Gateway does not attach to the persistent shell.
3. Gateway starts a separate outbound SSH process requesting the target's SFTP subsystem (conceptually `ssh -T -s target sftp`).
4. Gateway relays the subsystem byte stream as the client's SFTP channel.
5. Closing SFTP does not affect the persistent shell.

The relay must be binary-clean. No text banner, debug output, logging, or shell initialization may be written into the SFTP protocol stream. Diagnostics go to stderr or the Hub's own logs.

This separation is required for MobaXterm's SFTP browser to see the target's real filesystem.

## 3. Authentication and host keys

### Client to Hub

- Hub owns one or more SSH host keys.
- Client authentication is configured at the Hub boundary.
- Target-specific listeners or an unambiguous account/forced-command mapping select the target.
- Do not expose the listener publicly by default.

### Hub to target — phase one

- Hub-local target keys are provisioned explicitly.
- Key files are readable only by the Hub service account.
- OpenSSH known_hosts verification remains enabled.
- Unknown or changed target host keys fail closed pending operator verification.
- SH-02 centralizes downstream argv construction in `transport.build_target_command` for preflight, shell, exec and SFTP; the configured provider supplies authentication options after validating its own credentials. Strict verification is mandatory, with per-target known_hosts overrides. External SSH config, ambient agents and implicit password fallback are disabled. This module constructs commands only; process management belongs to later milestones.

### Windows Agent provider (SH-08)

ForwardedAgentProvider consumes a validated live socket from the current login or a private per-session reference. Transport supplies an explicit IdentityAgent, with no password fallback; hub_local still ignores agents. Listeners allow agent forwarding only for agent targets. Refresh affects subsequent connections, not running downstream processes.

Agent availability is tied to the client connection that forwarded it. If Windows disconnects, the Hub must not assume it can authenticate new outbound connections with that agent. Existing authenticated downstream SSH processes may continue.

## 4. Persistence backend

The gateway depends on a small interface, not directly on tmux commands. The first adapter is TmuxBackend.

Minimum operations:
- ensure_session(target_profile)
- attach(session_id)
- detach(session_id)
- list_sessions()
- terminate(session_id)
- health(session_id)

SH-07 managed deployment uses a separate foreground tmux service and native sshd listener units in separate systemd cgroups. Backend selection is configuration-driven. A different Linux distribution can select another compatible persistence tool by installing an adapter; the core target model does not depend on Debian package names.

## 5. Target and session profiles

A target describes network and SSH identity:
- host/address and port
- remote username
- host-key verification policy
- credential provider reference

A session profile describes interactive environment:
- persistence backend
- optional initial working directory
- optional environment variables
- optional initialization commands
- logging and retention policy

Initialization executes only when a new persistent session is created. Reattachment must preserve the live shell's cwd, environment, virtualenv, and running processes without replaying initialization.

SFTP is associated with the target, not with the shell's current directory or environment.

## 6. Logging

- Shell output is continuously written to a restricted per-session transcript.
- SFTP binary streams are never transcript-logged.
- Archive/rotation must avoid losing bytes during file descriptor changes.
- A readable text export may be generated separately from the raw terminal stream.
- Clear-history affects terminal scrollback only; it must not restart the shell or alter its environment.
- Normal exit and detected failure trigger finalization, but crash safety relies on continuous writes rather than exit hooks alone.

## 7. Failure and recovery boundaries

- Windows client disconnect: persistent Hub session remains.
- SFTP client disconnect: only the SFTP channel closes.
- Hub-to-target SSH disconnect: current remote shell is lost unless the target application itself has independent persistence. Recovery creates a new shell and reruns initialization; it must not replay arbitrary commands.
- Hub reboot: Hub-side tmux and outbound SSH processes are lost unless separately configured for OS-level recovery; no claim of surviving a Hub reboot is made in the first release.
- Target reboot: downstream SSH session ends; a new session is required.
- Agent unavailable: forwarded-agent authentication cannot create new outbound connections; local-key mode is unaffected.

## 8. Security baseline

- Bind listeners only to configured trusted LAN/VPN interfaces.
- Use key-based client authentication.
- Verify target host keys.
- Restrict private keys, configuration, state, and logs to the service account.
- Do not log secrets, SFTP payloads, or private-key contents.
- Avoid shell interpolation from untrusted client-controlled values.
- Do not run the gateway as root unless a narrowly documented OS requirement demands it.
