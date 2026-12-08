# SH-06 terminal transcripts and lifecycle

Status: code implemented; full pytest and live acceptance deferred to SH-09.

## Configuration and storage

~~~toml
[logging]
max_size_mib = 50
rotate_seconds = 86400
retention_days = 30

[sessions.n2830-default]
target = "n2830"
logging = true
~~~

A new session has a private directory under hub.log_dir/SESSION/INSTANCE, where INSTANCE is a UTC timestamp plus random suffix. Each instance has active.raw, a write lock, readiness and last-status files, and timestamped .raw/.txt pairs. Paths are local operator configuration; run with the dedicated runtime account. Existing pre-SH-06 sessions must be closed and explicitly recreated to start recording; no attempt is made to reconstruct their missing output.

For a logged session, SessionCoordinator asks TranscriptService to prepare a private instance and wraps the outbound SSH argv in the Python gate. TmuxSessionRuntime creates the persistent pane; its generic post-create hook lets TmuxPTYOutputTap resolve the pane ID, set the session-scoped log-instance option and attach the recorder with pipe-pane -O. TranscriptService waits for both recording status and readiness before the gate execs outbound SSH. The gate's readiness deadline is longer than the Hub's setup deadline, so a failed setup is cleaned up before SSH can start. This uses no bootstrap shell, launch marker, sleep holder, or respawn-pane. A pre-recorder startup failure is recorded as failed and the newly created runtime is terminated. The recorder reads pane output without text transformations into active.raw. A per-instance flock covers writes and rotation. Each write reopens active.raw, so no renamed-file descriptor continues to receive data. Raw bytes remain the primary record. The streaming text export strips ANSI controls approximately; it is not a terminal emulator and cannot reconstruct full-screen applications or edits exactly. Rotation may divide UTF-8 or escape sequences between files. A transcript contains output, including echoed input, not un-echoed keystrokes; it can contain sensitive material. Do not type or print private key material or secrets into a logged shell. Disable logging for sensitive sessions. SFTP never uses tmux or this recorder.

Size rotation occurs at the configured threshold; age rotation is checked even during idle input, and expired archived pairs are pruned periodically and on archive. Retention does not impose a global disk quota or erase active logs; monitor free space. Writes are flushed to the OS; archive fsyncs raw/text, not every chunk. Power loss, SIGKILL, disk full or a tmux pipe failure can lose buffered output or leave an unfinalized active.raw. The recorder reports its last status if possible, and a crashed recorder does not automatically restart or kill an already running shell. Last status is not a live health guarantee. Manual archive can recover surviving active files and missing text exports.

## Local CLI

~~~bash
ssh-hub session-log-status n2830-default
ssh-hub session-archive n2830-default
ssh-hub session-archive n2830-default --no-clear
ssh-hub session-archive n2830-default --clear-screen
ssh-hub session-close n2830-default
~~~

session-archive rotates currently persisted bytes, then clears the tmux scrollback by default if a matching healthy recorded pane exists. TranscriptService owns the archive policy; TmuxPTYOutputTap performs the tmux-specific clear. It refuses to clear an active unrecorded/unhealthy session; use --no-clear to salvage logs. Bytes still queued in tmux/OS pipes are not lost by rotation, but may appear in the next segment. The current visible screen and Windows client's local scrollback are independent of tmux history. --clear-screen additionally sends Ctrl-L; use only when the remote shell is idle, because an active application may interpret it differently. No automatic command injection or forced screen clear occurs. --no-clear performs archival only. Archive does not detach or restart the shell, change cwd or rerun initialization.

When the runtime's PTY closes normally, the remote exits, or SSH detects failure, the output tap receives EOF and the recorder finalizes the transcript. Explicit session-close kills the managed pane and triggers the same path; the logger may still be finishing when the CLI returns. Detach or Windows disconnect does not close the pipe. On abnormal process death, surviving active.raw remains available for manual recovery; SH-09 must verify real tmux EOF drain and service lifetime. No claims of lossless capture across power loss.

## Deferred acceptance

Run high-volume and idle rotation, manual rotation during continuous output, normal exit, network interruption, client disconnect, disk full, permissions, retention, disabled logging and SFTP isolation tests. Compare concatenated raw bytes to known output. Confirm remote PID/cwd/env across archive and verify that no clear operation reaches an active application unless explicitly requested. Validate memory/disk/CPU usage on the actual Hub.

## DtachBackend output observation (SH-12)

When dtach is selected, DtachPTYOutputTap connects a dedicated observer to the dtach 0.9 Unix socket. The observer sends the dtach client MSG_ATTACH and MSG_REDRAW/REDRAW_NONE packets, then the worker execs the same Recorder with the observer socket as stdin. REDRAW_NONE is essential: it prevents the observer from changing the window size chosen by interactive clients. The observer creates no second PTY and no output-pump thread.

The observer uses dtach's internal client packet layout, so the runtime and environment checks pin the supported binary to dtach 0.9. Do not remove this guard without revalidating the packet layout and live output capture on the target architecture.

The recorder now treats SIGTERM as a graceful stop as well as EOF: it rotates/finalizes the current raw stream, marks the instance closed and releases the tap lock. This lets the dtach observer service stop without leaving an unfinished active.raw file. Tmux continues to use its existing pipe-pane output tap.

Dtach has no retained terminal scrollback. `session-archive` therefore rotates persisted transcript data only by default; `--clear-screen` is rejected. Tmux keeps its existing history-clear behavior.
