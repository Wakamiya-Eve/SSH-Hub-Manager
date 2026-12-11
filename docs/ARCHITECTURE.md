# Architecture

## 1. System boundary

SSH Hub Manager runs on a Linux host that is expected to remain online. A Windows client (initially MobaXterm) connects to a logical endpoint on that Hub. The endpoint identifies one configured target.

The Hub terminates the client SSH transport and creates a separate outbound SSH transport to the real target. The client therefore trusts the Hub's SSH host key; the Hub verifies the target's host key independently.

This is not transparent TCP forwarding. It is an SSH application-layer gateway that presents a target-specific logical endpoint.

## 2. Two independent channel paths

### Interactive shell

SH-04 originally used one dedicated native OpenSSH sshd listener per configured session port. SH-13 replaces the active listener path with an AsyncSSH protocol gateway while retaining the legacy sshd renderer for rollback. The gateway enforces public-key authentication and invokes the fixed gateway-dispatch command as a non-root runtime account for shell, Exec and SFTP session channels. Exec commands are forwarded unchanged to the configured target and are never evaluated on the Hub. The configured persistent backend is isolated from SSH request classification. Tmux disables client keybindings that expose Hub-local commands; dtach passes the PTY through without tmux terminal emulation. SH-13 also maps TCP and StreamLocal forwarding channels to the configured target.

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


### SH-13 SSH forwarding channels

The AsyncSSH server accepts the SSH forwarding request types which can be mapped without changing the Hub's persistence boundary:

- direct-tcpip is tunneled over the lazy target-side SSH connection. Destination name resolution and connection occur on the target. This supports local forwarding, dynamic SOCKS, stdio forwarding and ProxyJump-style channels.
- tcpip-forward is implemented by asking the target SSH server to create the remote listener. Each accepted target-side connection is opened back to the frontend client as a forwarded-tcpip channel.
- direct StreamLocal and remote StreamLocal forwarding use the corresponding target-side SSH channel/listener APIs.
- AsyncSSH owns frontend channel framing, channel windows, backpressure, EOF, half-close and multiplexing. The forwarding bridge does not create local TCP destinations for direct-tcpip requests.
- The target's own sshd policy governs target-side forwarding. Frontend authorized_keys restrictions are also enforced: no-port-forwarding and permitopen are handled by AsyncSSH; permitlisten is checked by the Hub before creating a target listener.
- X11 uses the AsyncSSH frontend proxy and a Hub-managed Xauthority file, then starts downstream OpenSSH with untrusted -X forwarding. X11 in a persistent shell is tied to the frontend connection which created that downstream shell.
- The existing SH-08 agent provider may use the frontend agent socket for Hub-to-target authentication. It does not forward that agent onward from the target shell.

TUN/TAP, GSSAPI, password authentication, arbitrary subsystems and arbitrary Hub-local Exec are not enabled. See CHANNEL_GATEWAY.md for the detailed mapping and acceptance matrix.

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

## 4. Session Runtime and transcript boundaries

The gateway does not own persistent-session or transcript lifecycle details. SH-11 separates four responsibilities:

- **Gateway Shell** validates the SSH shell request, selects the configured target/profile and builds the outbound SSH argv. It delegates persistent-session work to SessionCoordinator.
- **SessionCoordinator** orders create-once, optional transcript preparation, output-tap attachment/readiness, attach, and archive operations. It does not issue tmux commands.
- **SessionRuntime** is the backend-neutral protocol for create/attach/detach/list/terminate/health plus a lifecycle lock and a generic post-create hook. The hook runs inside the runtime's create transaction so an initial launch gate cannot race with a second attach.
- **PTYOutputTap** is a separate capability that connects a byte-preserving consumer to a runtime's PTY output. A runtime that does not support output tapping can still serve sessions with logging disabled.
- **TranscriptService** owns recording-instance creation, recorder command construction, readiness/failure handling, storage/rotation/archive policy and status. It knows the PTYOutputTap contract, not tmux commands.
- **SessionHistory** is an optional capability for clearing retained terminal history. A runtime without this capability can still archive with `--no-clear`.

The tmux implementation is split into `TmuxSessionRuntime` and `TmuxPTYOutputTap` (`pipe-pane`). SH-12 adds parallel `DtachSessionRuntime` and `DtachPTYOutputTap` adapters. Dtach uses one foreground master per session and a dedicated dtach 0.9 observer socket; the observer passes raw PTY bytes directly to the existing Recorder using REDRAW_NONE, without a second PTY or output-pump thread. Dtach omits SessionHistory because it has no retained scrollback; archive is storage-only and `--clear-screen` is rejected. The public backend facades compose these adapters with the same SessionCoordinator and TranscriptService.

The runtime protocol deliberately contains no LogSpec, log directory, rotation, RAW/TXT export or retention concepts. Both backends reuse the existing SH-06 transcript storage implementation. The dtach observer relies on an internal, version-pinned dtach 0.9 client protocol; other versions are rejected until revalidated.

Managed tmux deployment uses a shared foreground backend service separate from AsyncSSH channel-gateway units. Managed dtach deployment instead runs each master and recorder as transient systemd user services, outside the gateway cgroup, and requires user lingering. Backend selection remains configuration-driven; target and SSH semantics do not depend on the selected persistence tool.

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

## 6. Transcript recording

- TranscriptService prepares a private per-instance directory and a launch gate before a new logged runtime is created.
- SessionCoordinator supplies the recorder command to PTYOutputTap and waits for the recorder's ready/status files before the gate execs outbound SSH. A failed recorder startup terminates only the newly created runtime and marks the instance failed where possible.
- TmuxPTYOutputTap implements capture with `pipe-pane -O`; the recorder receives pane output as bytes. Other runtimes may provide another PTYOutputTap implementation.
- Storage, raw-byte writes, locking, size/time rotation, text export, retention, EOF finalization and crash recovery remain in the transcript storage/worker layer, independent of the runtime.
- SFTP binary streams are never transcript-logged.
- Archive/rotation must avoid losing bytes during file descriptor changes.
- Clear-history is an optional runtime capability and affects terminal scrollback only; it must not restart the shell or alter its environment.
- Normal exit and detected failure trigger finalization, but crash safety relies on continuous writes rather than exit hooks alone.

## 7. Failure and recovery boundaries

- Windows client disconnect: persistent Hub session remains.
- SFTP client disconnect: only the SFTP channel closes.
- Hub-to-target SSH disconnect: current remote shell is lost unless the target application itself has independent persistence. Recovery creates a new shell and reruns initialization; it must not replay arbitrary commands.
- Hub reboot: Hub-side runtime sessions and outbound SSH processes are lost unless separately configured for OS-level recovery; no claim of surviving a Hub reboot is made in the first release.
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

## 9. Local Dashboard (SH16)

The optional loopback FastAPI service shares the dtach account, TOML, runtime state and archive directory with the Gateway. See the [Dashboard technical guide](SH16_DASHBOARD.md) for the API, session identities and close/archive results.
