# Development Plan

## Product objective

Build a small, maintainable SSH gateway that runs on one always-on Linux host and provides persistent outbound SSH shell sessions plus target-native SFTP access to Windows SSH clients.

The Hub is generic. It does not depend on Armbian, Debian, N2830, QWRT, or any specific GPU server. Those machines are only the first integration fixtures.

## Architecture decisions

1. **Terminate SSH at the Hub.** The client connects to a target-specific SSH listener on the Hub. The Hub has its own host key and client-authentication policy, then opens a separate SSH connection to the target. This is an SSH application-layer gateway, not TCP passthrough.
2. **Dispatch by SSH channel request.** Interactive shell/PTY requests attach to a persistent Hub-side session. SSH exec requests are forwarded unchanged as one remote command string through downstream OpenSSH, preserving PTY or non-PTY mode. An SFTP subsystem request starts a separate downstream `ssh -T -s target sftp` process and relays its stdin/stdout/stderr as an SSH subsystem channel.
3. **Keep shell and SFTP lifecycles independent.** The persistent shell survives Windows disconnects. SFTP is created on demand and may close without affecting the shell.
4. **Use Hub-local credentials in phase one.** Target private keys remain on the Hub with strict file permissions. Target host keys are verified using a managed known_hosts file; do not disable host-key checking.
5. **Reserve a credential-provider interface.** A future Windows Agent Forwarding provider can supply signing operations for outbound SSH without storing target private keys on the Hub. It must not be required for phase-one operation.
6. **Abstract persistence backend selection.** tmux is the first backend. Select it through configuration and a small backend interface. Other operating-system families may use another supported tool or backend adapter.
7. **Prefer small components.** Python standard library, OpenSSH, tmux, and systemd are sufficient for the first releases. SH16 adds an optional local Dashboard for dtach deployments.

## Milestones

### SH-00 — Repository bootstrap — complete
- Add project overview, architecture, plan, configuration examples, source package skeleton, scripts, service example, and tests layout.
- No production gateway implementation is claimed.

### SH-01 — Runtime and configuration foundation — complete
- Detect Linux platform and required executables: Python 3.11+, OpenSSH client, ssh-keygen, and the configured session backend command.
- Load and strictly validate TOML using Python's standard-library `tomllib`.
- Define immutable data models for Hub settings, client auth, targets, sessions, initialization profiles, session backend, and credential providers.
- Provide CLI commands: `config-check`, `env-check`, `targets`, and `preflight`.
- Implement Hub-local key preflight with BatchMode, public-key-only authentication, strict known_hosts verification, connection timeout, and no shell interpolation.
- Recognize `forwarded_agent` as a reserved provider kind, but report it as not implemented until SH-08.
- Add pytest unit tests for parsing, validation, environment checks, SSH argv construction, failure handling, and CLI behavior.

**Acceptance:** a generic configuration validates without embedding the example machines; preflight can test each enabled target from the Hub host. Real network acceptance must be run on the selected Hub node after its local config, keys, and known_hosts have been provisioned.

### SH-02 — Hub-local target credentials and host verification — code implemented, acceptance pending
- Resolve target aliases through structured TOML host/user/port configuration, including IPv6 and non-default ports; do not implicitly consume external SSH config.
- Require explicit Hub-local key files and validate regular-file type, owner, readability and permission bits. No automatic credential migration.
- Require strict host-key verification and support global and per-target known_hosts files. Reject writable or missing trust files and disallow automatic host-key acceptance or update.
- Centralize provider selection and SSH argv construction in transport.py for preflight, persistent shell and SFTP subsystem requests. Shell/SFTP lifecycle remains SH-03 through SH-05.
- Keep forwarded_agent reserved for SH-08; no accidental agent fallback in Hub-local mode.
- Preserve noninteractive preflight with bounded timeout and per-target result; add pytest coverage of shared command policy, configuration and failure paths.

**Acceptance:** pytest and live preflight on N2830, QWRT (where SSH is supported), GPU-13 and GPU-14 remain pending. Unknown or changed host keys must fail closed. No real credentials or target network information are committed.

### SH-03 — Persistence backend abstraction — code implemented, acceptance pending
- Define a minimal interface: create/attach, list, detach, terminate, health.
- Implement tmux backend first.
- Make backend selection a config value; keep tmux-specific commands inside its adapter.
- Define behavior when the backend executable is missing.

- Use a dedicated private tmux socket, exact session names, a lifecycle lock, and lazy launch callbacks; do not touch existing user tmux sessions.
- Keep tmux health distinct from remote authentication health. No automatic command replay.

**Acceptance:** pytest execution and real detach/reattach tests are deferred to SH-09.

### SH-04 — Persistent shell path — code implemented, acceptance pending
- Implement target-specific SSH listeners and authenticated client entry.
- Route PTY + shell requests to the selected persistent session.
- Provide optional per-session initialization: working directory, environment variables, and commands.
- Initialization runs only when creating a new session; reattach does not re-run it.
- Avoid unsafe shell-string interpolation; validate profile inputs and quote arguments.

- Use native sshd with one explicit port per configured session and a fixed forced-command entrypoint. Public-key client auth only, no local exec or forwarding; SFTP remains disabled until SH-05.
- Initialize the actual interactive Bash via a temporary rcfile; no-profile sessions use the native remote login shell (including QWRT ash). Do not run initialization on reattach.
- Restrict tmux client keybindings and expose local CLI controls. Existing live sessions must be explicitly closed before changing their routing or profile.

**Acceptance:** pytest execution, actual sshd/PTY login, disconnect and reattach with unchanged remote PID/cwd/environment are deferred to SH-09.

### SH-05 — SFTP subsystem relay (critical MobaXterm requirement) — code implemented, acceptance pending
- Detect SFTP subsystem requests separately from interactive shell requests.
- Start a non-PTY downstream SFTP subsystem for the same target.
- Relay the SFTP byte stream without writing banners, logs, or diagnostic text into protocol stdout.
- Preserve target filesystem paths, ownership, permissions, and normal SFTP operations.
- Keep SFTP independent from tmux and persistent shell state.
- Verify behavior with MobaXterm's left-side SFTP browser, including listing, upload, download, rename, delete, and reconnect.
- Do not replace this requirement with browsing the Hub filesystem or an SSHFS-only workaround.

- Native sshd uses a fixed subsystem command marker and ForceCommand dispatcher; only the exact marker on a non-PTY channel is accepted. Replace the gateway process with downstream OpenSSH, inheriting binary descriptors directly. No tmux or transcript logger involved.

**Acceptance (SH-09):** one MobaXterm session connects to the Hub's target-specific endpoint; its terminal attaches to the persistent target shell while its SFTP browser operates on the real target filesystem. Validate actual sshd subsystem behavior and all file operations; QWRT must provide a real SFTP subsystem.

### SH-06 — Logging and lifecycle — code implemented, acceptance pending
- Record shell output continuously to per-session files with restrictive permissions.
- Support explicit archive/rotate and optional clear-history operations without restarting the shell or re-running initialization.
- Separate raw terminal stream from human-readable exports.
- Never log SFTP protocol payloads or private key material.
- Archive on normal shell exit and detected connection failure; use continuous writes so a Hub crash does not lose the entire session transcript.
- Add size-based/time-based rotation and configurable retention.

- Use a private per-instance tmux pipe-pane recorder, gated before outbound SSH starts. Rotate under a file lock with a fresh active file; save exact raw bytes and a best-effort UTF-8 text export. EOF archives; manual archive can recover crash leftovers. Clear history without injecting input by default; optional Ctrl-L requires an idle shell. No SFTP data is recorded.

**Acceptance (SH-09):** verify archive-and-clear preserves remote PID/cwd/environment/active command, startup and EOF capture, simultaneous rotation, disk-full behavior, retention, and resource use. pytest execution is deferred.

### SH-07 — Service deployment and operational CLI — code implemented, acceptance pending
- Provide a systemd unit example and setup/check scripts.
- Add CLI operations for config check, target preflight, open/attach, list/status, archive, and close.
- Bind listeners to an explicitly configured trusted interface by default.
- Document firewall and client known_hosts setup.

- Render separate foreground tmux backend and native sshd listener units. Managed mode requires tmux -N to prevent a server starting in a listener cgroup. Add bootstrap/check scripts and session-status.

**Acceptance (SH-09):** clean Linux deployment, sshd -t, cgroup isolation, listener restart survival and firewall checks.

### SH-08 — Windows Agent Forwarding extension — code implemented, acceptance pending
- Implement a credential-provider contract without changing gateway routing or session-backend APIs.
- Support forwarded-agent sockets only while available; expose clear unavailable/expired state.
- Refresh the socket reference on each new client login and allow an explicit refresh inside existing sessions.
- Do not promise new authentication after Windows disconnects; already established downstream SSH sessions may continue.

- Select a validated live per-session socket explicitly, refresh its private reference on new agent-enabled logins, and expose a restricted non-PTY refresh channel that remains open while its source agent is needed. Existing SSH shells attach without a new authentication. SFTP uses its own live agent or the registered session socket; no downstream agent forwarding. Local-key mode remains isolated.

**Acceptance (SH-09):** both providers coexist, agent expiry/refresh/new SFTP and retained SSH behavior are tested on Windows and Hub. Local-key mode works without Windows online.

### SH-09 — Reliability and long-duration validation
- Test network loss, target reboot, Hub reboot, listener restart, client sleep/resume, and SFTP reconnect.
- Measure memory, file descriptors, process count, log growth, and tmux history after 1 day and 30 days.
- Use bounded retries with backoff; never replay the last user command automatically.
- Document recovery boundaries.

**Acceptance:** no unbounded log/history growth; expected reconnect behavior is documented and verified.

## Initial integration matrix

| Target | Role | First-phase purpose |
|---|---|---|
| N2830 | Linux node | Primary shell, profile, SFTP test |
| QWRT | OpenWrt router | LAN/router integration experiment |
| GPU-13 | Remote Linux/GPU | Remote network and credentials |
| GPU-14 | Remote Linux/GPU | Remote network and SFTP validation |

The target list is test data only. Production configuration is operator-owned and must not embed these hosts.

## Out of scope for initial releases

- Public or multi-user web management
- Multi-user enterprise authorization and account provisioning
- Public-Internet exposure or Internet-facing bastion service
- Arbitrary SSH command replay after failure
- Database-backed inventory
- Cross-platform Hub support outside Linux
- Guaranteeing survival of a downstream shell across Hub reboot or target reboot

## Delivery principle

Implement one milestone at a time, with small commits and executable acceptance checks. Keep protocol gateway correctness (especially SFTP subsystem relay) separate from convenience features such as status UI or advanced automation.


### SH-10 — SSH Exec request transparent forwarding — code implemented, N2830 pytest acceptance passed (2026-12-08)

- Extend shared Target SSH Transport with an explicit `exec` mode while preserving the existing `preflight`, `shell` and `sftp` contracts.
- Pass the exact SSH_ORIGINAL_COMMAND value as one downstream OpenSSH command argument. Do not parse it, interpolate it into a Hub shell, or execute it locally.
- Preserve empty command strings and reject values containing NUL.
- Mirror the inbound PTY decision from sshd's SSH_TTY environment: request a downstream PTY only when the inbound request has one; otherwise use a non-PTY channel.
- Replace the gateway process with downstream OpenSSH so stdin/stdout/stderr, EOF, backpressure, signals and exit status remain owned by the SSH channel/process path.
- Keep exact SFTP and agent-refresh markers on their existing dedicated paths; all other exec requests use the generic target exec path.
- Do not create, attach, inspect or require a SessionBackend for one-shot Exec requests.
- Add pytest coverage for transport argv, PTY/non-PTY behavior, command fidelity, empty/NUL input, credential-provider policy, reserved-channel dispatch and failure paths.

**Acceptance:** N2830 pulled commit `0fbbe64a4d595d2aadd073b76e2ce376e2240a17`; targeted invalid-command tests passed (6), SH-10 regression tests passed (62), and full pytest passed (124). This is code-level acceptance only; no sshd/systemd deployment, live target command, MobaXterm, SCP or forwarding acceptance is claimed.


### SH-11 — Session Runtime and Transcript Service decoupling — N2830 pytest accepted (132 passed, 2026-12-08)

This milestone separated SSH/session lifecycle from the selected persistent PTY runtime and transcript storage/recording from runtime-specific output capture. It established the adapter boundary used by the SH-12 dtach implementation.

- **SH-11-01 — SessionRuntime Protocol:** define a backend-neutral runtime lifecycle contract with a generic post-create hook and lifecycle lock. Remove LogSpec and transcript/archive methods from the runtime contract.
- **SH-11-02 — Session Coordinator:** extract create-once, lazy launch, recorder gate/readiness, attach and archive orchestration from Gateway Shell into SessionCoordinator.
- **SH-11-03 — Recorder lifecycle extraction:** move recording-instance preparation, recorder startup, readiness verification, startup failure handling and archive policy into TranscriptService. Keep recorder process and storage worker behavior independent from the runtime.
- **SH-11-04 — Generic PTY Output Tap:** define attach/detach/active-identity operations for byte-preserving PTY output consumers, plus an optional SessionHistory capability for runtimes that can clear scrollback.
- **SH-11-05 — Tmux compatibility adapter:** split TmuxSessionRuntime from TmuxPTYOutputTap and retain TmuxBackend as a compatibility facade delegating legacy calls to SessionCoordinator.
- **SH-11-06 — Preserve SH-06:** retain private per-instance storage, RAW/TXT outputs, locking, size/time rotation, retention, readiness/status, EOF finalization, archive recovery, safe clear-history and explicit Ctrl-L behavior. Do not introduce a new resident service or recorder supervisor.

**Acceptance:** N2830 full pytest regression passed (132 passed, 2026-12-08). This confirms the SH-11 decoupling baseline only; live dtach implementation and runtime-specific acceptance are handled by SH-12.

### SH-12 — DtachBackend independent implementation — code and tests added; N2830 acceptance pending

- Implement DtachSessionRuntime as a parallel SessionRuntime adapter. Keep TmuxBackend independently selectable and available for rollback.
- Use one foreground dtach master per logical session. Keep SSH request classification, inbound authentication, host-key management, outbound SSH construction, Exec forwarding and SFTP routing outside the backend.
- Attach client PTYs directly to dtach, synchronize terminal size with SIGWINCH, track interactive Attach/Detach, and support multiple clients sharing one PTY.
- Implement a dedicated output observer using dtach 0.9's client socket protocol with REDRAW_NONE. Pass the byte stream directly to the existing Recorder; do not allocate a second PTY, a second dtach attach process, or an output-pump thread.
- Pin the observer protocol to dtach 0.9 and reject unvalidated versions.
- In managed mode, run each dtach master and recorder as separate transient systemd user services, outside the sshd listener cgroup. Require an active user manager and lingering; do not add a permanent Python supervisor.
- Reuse SessionCoordinator, TranscriptService and SH-06 storage/rotation/finalization. Dtach has no retained scrollback, so archive is storage-only and `--clear-screen` is unsupported.
- Add tests for runtime lifecycle/rollback, multi-client tracking/detach, raw output bytes, observer protocol, recorder SIGTERM/EOF finalization, systemd service isolation, configuration and environment checks, plus a live dtach integration test when dtach is installed.

**Acceptance:** N2830 focused and full pytest; then manually verify MobaXterm PTY display, Remote Monitoring, resize, disconnect/reattach, multiple clients, long output, transcript capture and explicit termination. Do not switch production config from tmux until this acceptance passes. Backend switching does not migrate sessions; rollback is a config change back to tmux after closing dtach sessions.


### SH-14 — Current terminal restoration

The goal is to restore the current live terminal view for a reconnecting client,
not to replay the complete transcript archive. A recognized clear-screen/reset
operation discards pre-clear RAW replay data; archived RAW/TXT files remain
separate and are never the source of terminal restoration.

- **SH14-00 — Terminal Restore Contract (complete):** add the backend-neutral
  `TerminalRestoreMode` and `TerminalAttachRestorer` contract, with explicit
  `NATIVE`, `RAW_REPLAY`, and `UNSUPPORTED` semantics. Add a direct
  pass-through restorer that calls the native attach exactly once for NATIVE
  backends, or attaches without a restoration guarantee for UNSUPPORTED
  backends. Reserve the same strategy interface for a future VT-aware adapter;
  do not implement a VT parser/emulator in this milestone.
- **SH14-01 — RAW Replay POC (complete):** use the existing dtach 0.9
  observer connection to capture raw ordinary-shell output. Expose a
  `DtachRawReplayRestorer` which writes the snapshot only to the attaching
  client's terminal, then invokes the normal dtach attach once. Replay never
  enters the shared PTY.
- **SH14-02 — Bounded current-view buffer (complete):** add one process-resident
  buffer per dtach session, default 256 KiB and hard-capped at 4 MiB. Recognized
  clear/reset sequences invalidate earlier bytes. Buffer-only mode operates
  without SH-06 logging or transcript files. When logging is enabled, the
  existing Recorder maintains the buffer in-process; it does not open a second
  dtach observer connection or spawn a recorder child.
- **SH14-03 — Replay/live handoff (complete):** add an atomic LIVE subscription
  to the observer control socket. The single observer event loop orders each
  output chunk either before the subscription (inside its snapshot) or after
  it (in the client's bounded live queue). The new client receives the
  snapshot followed by every subsequent byte in order, with no gap or overlap.
  The dtach attach process remains responsible for input, terminal mode and
  resize handling; its stdout is suppressed to prevent duplicate output.
  Per-client pending queues are bounded and slow clients are disconnected.
- **SH14-04 — Coordinator integration (complete):** inject the backend's
  declared restorer into SessionCoordinator. TmuxBackend supplies NATIVE;
  DtachBackend supplies RAW_REPLAY; custom runtimes default to UNSUPPORTED.
  open_session() ensures the session, prepares the restore source, and delegates
  exactly one attach through the selected strategy. New unlogged dtach sessions
  use a replay readiness launch gate; logged sessions reuse the Recorder's
  observer/control socket. Existing dtach sessions start buffer-only observation
  before their next attach when no observer is active. New sessions gate the
  first downstream SSH command until the observer is ready.
- **SH14-05 — Automated regression (implemented):** tests cover tmux native
  attach selection, dtach RAW strategy injection, coordinator gate/prepare/
  attach ordering, observer snapshot/live handoff, transcript coexistence,
  bounded slow-client handling and per-client output isolation. This is test
  work, not another production feature milestone; execute it with the full
  pytest suite after pulling.
- **SH14-06 — MobaXterm live acceptance (pending operator validation):** manually
  validate a real SSH client reconnect, restored terminal view, continued live
  output, resize, multiple clients and disconnect. No new production feature is
  planned; only fix defects found during this acceptance.

SH14-00 through SH14-04 complete the SH14 production implementation. SH14-05
is automated regression testing and its test code is included; SH14-06 is
manual MobaXterm acceptance and requires the real Hub/client environment.
Neither stage defines additional core runtime features.
SSH authentication, Session Identity and SessionRuntime lifecycle remain unchanged.

## SH16 — Local dtach Dashboard

SH16-01 through SH16-07 implement runtime discovery, archived TXT access, lifecycle operations, the loopback API and browser UI. SH16-08 supplies the optional systemd unit, [deployment and live acceptance steps](SH16_DEPLOYMENT.md) and [technical reference](SH16_DASHBOARD.md). Validate real session recovery and TXT export on the deployed Hub.
