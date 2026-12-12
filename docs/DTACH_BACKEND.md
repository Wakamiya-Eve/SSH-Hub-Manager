# SH-12 DtachBackend

Status: implementation and unit/integration tests added; N2830 pytest acceptance and live MobaXterm acceptance remain pending.

## Scope and boundary

DtachBackend is a parallel implementation of the SH-11 SessionRuntime contract. It replaces only the Hub-side persistent PTY runtime. It does not change:

- inbound SSH authentication, host keys, request classification or Exec/SFTP routing;
- outbound SSH command construction, target host-key verification or credential providers;
- SessionCoordinator and TranscriptService policy;
- SH-06 transcript storage, RAW/TXT export, rotation, retention or EOF finalization.

The first SSH connection still terminates at the Hub. The Hub owns the persistent PTY and the downstream SSH process to the target. The target does not need dtach, tmux or any persistence software.

## Runtime behavior

One foreground \`dtach -N\` master is created per logical Hub session. The master owns the persistent PTY and starts the existing gated outbound SSH command. The post-create hook attaches the recorder before the launch gate releases the outbound SSH process.

A client attaches with the equivalent of:

~~~bash
dtach -a SESSION_SOCKET -E -z -r winch
~~~

The client inherits the sshd-provided PTY. Dtach does not interpret terminal escape sequences or draw a status bar. It forwards the target PTY byte stream to attached clients. Client disconnect detaches that client; it does not terminate the dtach master or downstream SSH process. Explicit session termination closes the master and its PTY child.

- \`-E\` disables dtach's detach character so the byte is delivered to the remote program.
- \`-z\` disables local suspend-key handling.
- \`-r winch\` synchronizes the PTY window size and sends SIGWINCH to the foreground remote process.

Multiple clients share input/output. The most recent attach/resize controls the shared PTY size. Clients with substantially different dimensions may display imperfectly; use separate logical sessions when independent terminal sizes or input are required.

Dtach does not retain tmux-style scrollback or reconstruct previous screen contents. MobaXterm owns its local scrollback. On reattach, the remote application may redraw its current view after receiving SIGWINCH; this is not equivalent to restoring a tmux history buffer.

## Output observation, SH-06 and SH-14

Upstream dtach 0.9 broadcasts PTY output to all attached clients. DtachPTYOutputTap creates one dedicated observer connection to the session's Unix socket. The observer sends the dtach 0.9 `MSG_ATTACH` and `MSG_REDRAW/REDRAW_NONE` control packets; `REDRAW_NONE` prevents it from overwriting the window size selected by real interactive clients.

With logging enabled, the launcher execs the existing `session_log record` process in place. The Recorder inherits the observer socket as stdin and maintains the bounded replay buffer and live fan-out while writing the normal transcript. This adds no recorder child process. With logging disabled, the launcher itself runs in buffer-only mode. Both paths use one observer connection, one worker process and one PTY.

The replay buffer defaults to 256 KiB per session and is hard-capped at 4 MiB. It is not the transcript archive and does not scan RAW/TXT files. Recognized ordinary-shell clear/reset sequences discard pre-clear bytes. The buffer is process-resident and disappears when the observer stops or the session terminates. In managed mode it survives listener restarts with the observer service.

The private replay control socket supports PING, SNAPSHOT and LIVE requests. A LIVE request captures the current bounded snapshot and registers the client as a live subscriber in the same event-loop turn. Later observer chunks are queued behind the snapshot. Therefore each chunk is either part of the snapshot or part of the live stream, never both or neither. Per-client pending output is capped at twice the configured replay-buffer capacity plus 64 KiB; a slow subscriber is disconnected rather than blocking the shared observer or growing memory without limit.

`DtachRawReplayRestorer` writes the snapshot and subsequent live bytes only to the attaching client's stdout. It then runs one normal dtach attach with stdout redirected to `DEVNULL`; dtach continues to own keyboard input, terminal raw mode and resize handling, while its duplicate output is discarded. The restorer clears the new terminal before replay and restores cursor visibility on exit. SessionCoordinator injects this RAW_REPLAY strategy for DtachBackend. A no-logging session uses a replay readiness gate before the first downstream SSH command; a logged session reuses the Recorder's observer/control socket. Existing sessions start buffer-only observation on first attach if no observer is active. If an already-running session had no observer before this version was deployed, output emitted before that first observer becomes ready cannot be recovered; subsequent reconnects are covered.

This is RAW output replay, not VT screen reconstruction. Cursor position, alternate-screen state, terminal modes and exact visible rows are not reconstructed. Full-screen applications remain outside this implementation.

The observer packet layout is an internal dtach 0.9 client protocol, not a documented stable public API. The implementation pins the accepted version to dtach 0.9 and fails environment/configuration checks for other versions until the protocol is revalidated. Do not silently remove this version check or assume future dtach versions are wire-compatible.

## Managed systemd mode

Tmux has one shared foreground server. Dtach does not: it has one master per session. To preserve the SH-07 lifetime boundary without adding a custom always-on supervisor:

- each dtach master runs as its own transient systemd **user** service;
- dtach listeners use a separate `ssh-hub-listener-dtach@.service` template, leaving the existing tmux listener template untouched;
- each recorder/observer runs as a separate transient systemd **user** service;
- both are outside the system sshd listener's cgroup;
- the listener can restart without killing the managed session or recorder;
- when the dtach PTY closes, the recorder receives EOF, finalizes and its transient unit exits.

Managed dtach mode requires \`systemd-run\`, \`systemctl\`, \`loginctl\`, \`runuser\`, an active systemd user manager, and user lingering for the runtime account. Enable lingering once as administrator:

~~~bash
sudo loginctl enable-linger ssh-hub
~~~

Replace \`ssh-hub\` with the actual Hub runtime account. Run \`ssh-hub deploy-check\` as that account. The generated listener preflight invokes \`backend-ready\` as the runtime user, not root. The runtime derives \`XDG_RUNTIME_DIR=/run/user/UID\` and the user bus address from its own UID.

For interactive sessions, the transient dtach service must receive the
frontend PTY's terminal type. systemd services do not automatically inherit
the environment of the process which invoked `systemd-run`, so the session
launcher explicitly uses `--setenv=TERM` when TERM is present in the caller's
environment. This copies the current session value into that service; it does
not hard-code `xterm` or modify the systemd user manager's global environment.
The recorder/observer service is not an interactive terminal and does not
need this setting.

Manual mode (\`hub.require_backend_service = false\`) starts detached dtach masters and recorder workers directly. It is suitable for manual operation; use managed mode when listener restarts must be isolated by systemd.

## Configuration

Set the global backend and every session's backend consistently:

~~~toml
[hub]
require_backend_service = true

[session_backend]
type = "dtach"
command = "dtach"

[sessions.n2830-default]
target = "n2830"
backend = "dtach"
logging = true
~~~

Close sessions using the currently selected backend before changing backend configuration. Dtach and tmux have separate state directories; switching the config does not migrate or terminate sessions in the other backend. TmuxBackend remains available for rollback. The current TOML contract selects one backend globally, so all sessions in a config must use the same backend. To run tmux and dtach side by side during acceptance, use separate config files and distinct listener ports, with the tmux and dtach listener templates kept separate.

## Validation

The test suite covers:

- create-once, lifecycle lock, health/list, rollback and termination;
- interactive client marker tracking and multi-client detach;
- attach options for direct PTY use and the `-r winch` window-size propagation mode;
- observer packet layout, REDRAW_NONE and byte-for-byte output;
- recorder EOF/SIGTERM finalization;
- managed transient-service command construction and deployment checks;
- configuration and environment version guards;
- a live dtach PTY-output integration test, skipped when dtach is not installed.

Code-level tests do not replace N2830 acceptance. After pulling, install/verify dtach 0.9, run focused and full pytest suites, then perform manual MobaXterm acceptance before changing the production session backend. Verify Remote Monitoring, resize, disconnect/reattach, multiple clients, long output, transcript capture and explicit termination.
