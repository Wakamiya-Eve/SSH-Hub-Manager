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

- \`lifecycle_lock()\`: a cross-process lock for multi-step lifecycle operations.
- \`ensure_session(name, launch, on_created=None)\`: create once. The launch callback is lazy and is not called for an existing session. If a new session is created, \`on_created\` runs before the creation transaction releases its lock.
- \`attach(name)\`: attach the current client to the existing PTY.
- \`detach(name)\`: detach clients without terminating the persistent process.
- \`list_sessions()\`, \`health(name)\`, and \`terminate(name)\`.

The post-create hook is intentionally generic. SessionRuntime does not know why a caller needs it. SessionCoordinator uses it to attach the recorder while the launch gate is still waiting, then verifies readiness before the gate can exec outbound SSH. A failure in the hook causes the newly created runtime to be rolled back; the coordinator records the transcript startup failure where possible.

## PTY output tap

\`PTYOutputTap.attach(name, tap_id, command)\` connects the runtime's PTY output to a command that reads bytes from stdin. \`active_id(name)\` returns the identity associated with the live tap, and \`detach(name, tap_id)\` closes the stream so the consumer receives EOF. The interface is transport-level: it does not know that the consumer writes active.raw or creates TXT exports.

Tmux implements this with \`pipe-pane -O\`, a pane-scoped tap identity, and a direct recorder process. The recorder is not a new always-on service; one recorder exists only for each logged live session.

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

\`TmuxSessionRuntime\` implements SessionRuntime. \`TmuxPTYOutputTap\` implements PTYOutputTap and SessionHistory. \`TmuxBackend\` composes them with SessionCoordinator and TranscriptService and retains the previous \`ensure_session(..., log=...)\` and \`archive(...)\` entry points for existing callers.

New gateway code uses \`backend.coordinator.open_session(...)\`; CLI archive/status uses SessionCoordinator/TranscriptService. The compatibility facade must not become the place where new runtime-specific transcript logic is added.

## dtach readiness boundary

SH-11 establishes the interface only; it does not implement dtach. A future dtach adapter must implement SessionRuntime and preserve create-once, attach/detach, termination, health and lifecycle serialization. If it can expose a byte stream from the managed PTY, it can implement PTYOutputTap and reuse TranscriptService without importing tmux or session_log internals. If it cannot clear scrollback, it simply omits SessionHistory; archive-only operation remains available with \`--no-clear\`.

A dtach implementation must not add a permanently running polling helper, recorder supervisor or duplicate PTY process merely to satisfy these interfaces. Runtime-specific resource and reconnect behavior must be validated separately before selecting it in production.
