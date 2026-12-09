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
contract. For a connection that proceeds to interactive mode, the strategy
invokes the supplied normal runtime attach exactly once:

| Mode | Meaning | Attach behavior |
|---|---|---|
| `NATIVE` | The runtime already owns terminal restoration (for example, tmux). | Delegate directly to the native runtime attach. Do not perform RAW replay as well. |
| `RAW_REPLAY` | The runtime has no native retained screen (for example, dtach). | Replay a bounded portion of the current session's output to this new client's terminal, then hand off to the normal live attach. Never replay into the shared PTY. |
| `UNSUPPORTED` | The runtime cannot restore prior terminal content. | Open the normal live attach without replay; do not block the connection or claim that restoration occurred. |

`DirectTerminalAttachRestorer` is the minimal pass-through implementation for
`NATIVE` and `UNSUPPORTED`. It invokes the runtime callback once and performs
no additional restoration. A RAW_REPLAY adapter will be added separately; it
must not read transcript archives.

The first RAW_REPLAY implementation targets ordinary interactive shells.
Full-screen applications may require VT-aware state such as cursor position,
alternate-screen state, terminal modes, and dimensions. This remains a future
adapter behind the same `TerminalAttachRestorer` contract; SH-14-00 adds no VT
parser, emulator, or snapshot format.

SH-14-00 defines these types and semantics only. It does not yet wire a
restorer into SessionCoordinator or change either backend's runtime behavior.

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

Upstream dtach 0.9 sends plain PTY output to attached clients and accepts fixed-size control packets on the client socket. DtachPTYOutputTap opens a dedicated observer connection, sends MSG_ATTACH and MSG_REDRAW/REDRAW_NONE, then passes that socket directly as stdin to the existing Recorder. REDRAW_NONE prevents the observer from changing the interactive clients' window size. It allocates no second PTY, starts no second dtach attach process, and adds no output-pump thread.

The control packet layout is an internal dtach 0.9 protocol, not a documented stable API. The implementation explicitly pins the supported version to 0.9 and rejects other versions until the observer protocol is revalidated. The observer and recorder reuse TranscriptService and the existing SH-06 storage/rotation/finalization implementation.

Because dtach has no retained scrollback, archive is storage-only by default. The CLI rejects `--clear-screen` for dtach. Tmux archive and history-clearing behavior remains unchanged.

## Managed lifetime

In managed mode, each dtach master and each recorder run as separate transient systemd user services, outside the system sshd listener's cgroup. Restarting a listener therefore does not terminate the session or recorder. This requires an active systemd user manager and user lingering for the runtime account. No permanent Python supervisor is introduced.

TmuxBackend remains available as the rollback backend. Backend switching does not migrate or terminate sessions; close sessions before changing the configured backend. Do not switch the production configuration until N2830 pytest and live MobaXterm acceptance pass.
