# Session Runtime contract (SH-11)

## Responsibility boundaries

| Component | Owns | Must not own |
|---|---|---|
| Gateway Shell | SSH request validation, target/profile selection, outbound SSH argv | tmux commands, recorder files, archive policy |
| SessionCoordinator | create-once orchestration, launch gating, recorder readiness ordering, attach and archive delegation | backend-specific process commands, transcript byte storage |
| SessionRuntime | persistent PTY create/attach/detach/list/terminate/health and lifecycle serialization | LogSpec, log paths, RAW/TXT files, rotation, retention |
| PTYOutputTap | connect/disconnect a byte-preserving consumer and identify the active tap | transcript formats, rotation and archive policy |
| TranscriptService | per-instance preparation, recorder command/readiness/failure lifecycle, archive/status policy | tmux command syntax |
| SessionHistory | optional terminal scrollback clearing | transcript persistence |

## Runtime protocol

A runtime provides:

- `lifecycle_lock()`: a cross-process lock for multi-step lifecycle operations.
- `ensure_session(name, launch, on_created=None)`: create once. The launch callback is lazy and is not called for an existing session. If a new session is created, `on_created` runs before the creation transaction releases its lock.
- `attach(name)`: attach the current client to the existing PTY.
- `detach(name)`: detach clients without terminating the persistent process.
- `list_sessions()`, `health(name)`, and `terminate(name)`.

The post-create hook is intentionally generic. SessionRuntime does not know why a caller needs it. SessionCoordinator uses it to attach the recorder while the launch gate is still waiting, then verifies readiness before the gate can exec outbound SSH. A failure in the hook causes the newly created runtime to be rolled back; the coordinator records the transcript startup failure where possible.

## Terminal attach restoration (SH-14)

Terminal restoration concerns the view presented to one newly attaching SSH
client. It is not transcript playback and must not write historical bytes into
the shared PTY or disturb already attached clients.

The restoration source is the current live session view, not the collection of
RAW/TXT transcript files, archived instances, or previous sessions. A
RAW_REPLAY implementation uses a bounded per-session live-output window. A
recognized clear-screen/reset operation invalidates pre-clear replay data, so
reattachment shows the post-clear view rather than resurrecting cleared output.
The buffer is not a second transcript archive.

`TerminalAttachRestorer.attach(name, live_attach)` is the backend-neutral
contract. The callback accepts an optional stdout target: NATIVE and
UNSUPPORTED adapters pass `None`; RAW_REPLAY redirects the native dtach
client's stdout to `DEVNULL` because the shared observer stream supplies
display output while dtach continues to own terminal input, raw mode and
window-size handling. Every strategy invokes the normal runtime attach once.

| Mode | Meaning | Attach behavior |
|---|---|---|
| `NATIVE` | The runtime already owns terminal restoration (for example, tmux). | Delegate directly to the native runtime attach. Do not perform RAW replay as well. |
| `RAW_REPLAY` | The runtime has no native retained screen (for example, dtach). | Atomically subscribe to the observer's ordered live stream, write the bounded snapshot to this client's terminal, then write every later byte from that same stream. Attach dtach once for input only; suppress its duplicate output. Never replay into the shared PTY. |
| `UNSUPPORTED` | The runtime cannot restore prior terminal content. | Open the normal live attach without replay; do not block the connection or claim that restoration occurred. |

The dtach observer and ReplayControlHub run on one event-loop thread. When a
LIVE request is accepted, the hub captures the current buffer and registers
the subscriber in the same event-loop turn. Every observer chunk is therefore
either processed before the request and included in the snapshot, or processed
after registration and queued as live output. The snapshot and live queue
cannot overlap or leave a gap at that boundary. Bytes already waiting in the
observer socket are handled in the same ordered stream; the boundary is the
observer reader's processing order, not a wall-clock timestamp.

Each subscriber has a bounded pending queue capped at twice the configured
replay-buffer capacity plus 64 KiB. A client that cannot consume output fast
enough is disconnected rather than allowing unbounded memory growth or
blocking the shared PTY observer. The buffer itself remains bounded at 256 KiB
by default and 4 MiB maximum.

New dtach sessions gate their first downstream SSH launch until the observer is
ready, so their initial shell output is captured. An already-running session
which has no observer when this version is first deployed can only begin
capturing when its next attach prepares the observer; output emitted before
that observer becomes ready cannot be reconstructed retroactively. After the
observer is active, subsequent disconnect/reconnect cycles use the bounded
buffer and ordered live handoff.

The RAW restorer clears the incoming terminal before replay, matching dtach's
normal attach behavior, and restores cursor visibility when the attach ends.
The dtach client process still handles keyboard input, terminal raw mode,
window-size reporting and SIGWINCH; its stdout is suppressed so only the
ordered observer stream reaches the new client.

This is RAW replay, not a VT screen snapshot. It does not reconstruct cursor
position, alternate-screen state, terminal modes, or exact visible rows.
Full-screen applications remain outside this first implementation.

SessionCoordinator injects one strategy selected by the backend facade:
TmuxBackend supplies NATIVE, DtachBackend supplies RAW_REPLAY, and a custom
runtime without a strategy defaults to UNSUPPORTED. open_session() calls
ensure_session(), then delegates the one runtime attach through that strategy.
For a new dtach session without transcript logging, gate_launch() holds the
downstream SSH command until prepare() has started the observer. With logging
enabled, the existing transcript gate starts the same observer/Recorder first;
prepare() verifies and reuses it. Existing dtach sessions prepare the observer
before attaching. The dtach runtime accepts an optional stdout target so RAW
replay can suppress duplicate output while preserving native input handling.

SH14-04 completes the coordinator integration. SH14-05 is automated regression
coverage; SH14-06 remains real MobaXterm client acceptance.

## PTY output tap

`PTYOutputTap.attach(name, tap_id, command)` connects the runtime's PTY output to a command that reads bytes from stdin. `active_id(name)` returns the identity associated with the live tap, and `detach(name, tap_id)` closes the stream so the consumer receives EOF. The interface is transport-level: it does not know that the consumer writes active.raw or creates TXT exports.

Tmux implements this with `pipe-pane -O`, a pane-scoped tap identity, and a direct recorder process. The recorder is not a new always-on service; one recorder exists only for each logged live session.

## Transcript lifecycle

1. SessionCoordinator builds the outbound SSH argv lazily.
2. TranscriptService creates the private per-instance directory and wraps the argv in the existing gate command.
3. SessionRuntime creates the PTY with the gate as its initial command.
4. The generic post-create hook attaches the PTYOutputTap recorder.
5. TranscriptService waits for both ready and recording status.
6. Only then does SessionRuntime release the create transaction; the gate execs the original outbound SSH argv.
7. When the PTY closes, the recorder receives EOF and finalizes the transcript.
8. Manual archive rotates persisted bytes. Scrollback clearing is performed only when the runtime supplies SessionHistory and the currently active tap identity still matches a healthy recording.

Storage primitives in session_log remain the source of truth for private directory/file permissions, locking, raw-byte writes, RAW/TXT exports, size/time rotation, retention, crash recovery and finalization. SH-11 changes their orchestration boundary, not their storage semantics.

## Tmux compatibility facade

`TmuxSessionRuntime` and `DtachSessionRuntime` implement SessionRuntime. `TmuxPTYOutputTap` and `DtachPTYOutputTap` implement PTYOutputTap. Only TmuxPTYOutputTap implements SessionHistory. Each backend facade composes its runtime and tap with SessionCoordinator and TranscriptService; TmuxBackend retains the previous `ensure_session(..., log=...)` and `archive(...)` entry points for existing callers.

New gateway code uses `backend.coordinator.open_session(...)`; CLI archive/status uses SessionCoordinator/TranscriptService. The compatibility facade must not become the place where new runtime-specific transcript logic is added.

## DtachBackend (SH-12)

SH-12 implements DtachSessionRuntime and DtachPTYOutputTap as parallel adapters. Dtach replaces only the Hub-side persistent PTY runtime. It does not participate in SSH request classification, inbound authentication, host-key management, outbound SSH construction, Exec forwarding or SFTP routing.

One foreground `dtach -N` master owns each logical session and its PTY. Interactive clients attach through dtach's normal client interface and inherit the sshd-provided PTY. The attach command disables dtach's detach character and suspend handling, and requests `SIGWINCH` redraw/window-size synchronization. Disconnecting a client detaches that client without terminating the master or downstream SSH process. Multiple clients share input/output; the most recent attach/resize controls the shared PTY size.

Dtach does not retain scrollback or reconstruct prior screen contents. MobaXterm retains its own local scrollback. On reattach, the remote application may redraw its current view after receiving SIGWINCH; this is not equivalent to tmux history restoration. Dtach is therefore not a drop-in replacement for tmux's scrollback feature.

## Dtach output observation

Upstream dtach 0.9 sends plain PTY output to attached clients and accepts fixed-size control packets on the client socket. DtachPTYOutputTap opens one dedicated observer connection and sends MSG_ATTACH plus MSG_REDRAW/REDRAW_NONE. REDRAW_NONE prevents the observer from changing the interactive clients' window size. It allocates no second PTY, starts no second dtach attach process, and adds no separate output-pump service.

With transcript logging enabled, the launcher execs the existing Recorder in place. The Recorder inherits the observer socket as stdin and maintains the replay buffer in the same process while writing the normal RAW/TXT transcript. There is no extra recorder child process. With logging disabled, the launcher itself runs in buffer-only mode and creates no transcript files. Both modes use one observer connection per session.

The control packet layout is an internal dtach 0.9 protocol, not a documented stable API. The implementation explicitly pins the supported version to 0.9 and rejects other versions until the observer protocol is revalidated. The recorder still uses TranscriptService and the existing SH-06 storage/rotation/finalization implementation.

## Dtach RAW replay buffer (SH14-01/02)

The dtach replay buffer is a separate, per-session, process-resident byte window.
Its default capacity is 256 KiB per session, with a hard implementation limit
of 4 MiB. The active observer process exposes a private Unix-domain control
socket for PING and snapshot requests. Snapshot data is copied to the attaching
client's terminal; it is never written back into the shared PTY.

The buffer is independent of SH-06 logging. In buffer-only mode it writes no
transcript files and does not inspect the log directory. If the transcript tap
is already active, its Recorder process maintains the same buffer and also
writes the transcript, avoiding a second observer connection or recorder child.

The buffer recognizes ordinary-shell clear/reset sequences (including
ESC[H + ESC[2J, ESC[2J, and RIS ESC-c). On a recognized sequence, bytes before
the latest clear/reset are discarded. The clear sequence itself is retained
when it fits, so a new client receives the clear operation before subsequent
output. The buffer then retains only the newest bytes up to its configured cap.

This is RAW replay, not a VT screen snapshot. It does not reconstruct cursor
position, alternate-screen state, terminal modes, or exact visible rows.
Full-screen applications remain outside this first implementation. The
restorer is exposed by DtachBackend but is not yet wired into SessionCoordinator;
SH14-04 will add backend-selected attach integration. Until then,
DtachReplayBuffer.start(name) explicitly starts buffer-only observation when
logging is disabled.

## Managed lifetime

In managed mode, each dtach master and each recorder run as separate transient systemd user services, outside the system sshd listener's cgroup. Restarting a listener therefore does not terminate the session or recorder. This requires an active systemd user manager and user lingering for the runtime account. No permanent Python supervisor is introduced.

TmuxBackend remains available as the rollback backend. Backend switching does not migrate or terminate sessions; close sessions before changing the configured backend. Do not switch the production configuration until N2830 pytest and live MobaXterm acceptance pass.
