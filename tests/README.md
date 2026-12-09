# Tests

SH-01 unit tests cover:

- TOML parsing, relative-path resolution, defaults, references, and invalid values.
- Linux/Python/OpenSSH/session-backend dependency reporting.
- Non-interactive SSH command construction, strict host-key policy, local key permissions, timeout/error handling, and the reserved Agent provider state.
- CLI config-check, target listing, and preflight argument handling.

SH-02 adds parametrized unit tests in `test_transport.py` for shared SSH options in three modes, named providers, known_hosts overrides, file permissions and ownership, strict host verification, IPv6, non-default ports, invalid hosts, reserved authentication and batch failure handling. These tests use temporary files and mocked processes; they do not establish real SSH sessions.

SH-03/04 add mocked tmux lifecycle tests, fixed sshd listener rendering and validation, shell dispatch tests, and local Bash subprocess initialization tests. Actual sshd/tmux/remote integration and all pytest execution are deferred to SH-09.

SH-05 adds SFTP dispatch, strict target selection and descriptor-handoff unit tests. SH-06 adds raw/text rotation, retention, recorder EOF, private permissions, per-instance isolation and mocked tmux archive tests. Full pytest and actual integration acceptance remain deferred to SH-09.

SH-07 adds deployment bundle rendering tests; SH-08 covers agent socket validation, reference refresh/expiry, provider isolation, command building, listener options and existing shell reattachment. Mock probes and real temporary Unix sockets do not replace actual forwarded signing tests in SH-09.

Run from the repository root:

```bash
pip install -e '.[dev]'
pytest -q
```

Future integration tests must cover tmux persistence and binary-clean SFTP subsystem relay. MobaXterm acceptance must include target-side directory listing, upload, download, rename, delete, and reconnect.


SH14-00 adds the terminal-restore contract tests. They verify that NATIVE and
UNSUPPORTED direct-attach modes invoke the normal runtime attach exactly once,
and that RAW_REPLAY cannot accidentally use the direct adapter. They do not
claim that replay or live terminal restoration is implemented; those tests
belong to SH14-01 onward.


SH14-01/02 add a dtach observer-backed RAW replay POC and bounded buffer tests:
byte-for-byte capture, buffer cap, clear/reset invalidation, client-only replay
ordering, buffer-only operation without transcript logging, and reuse of the
single observer when transcript recording is enabled. These tests do not claim
gap-free replay/live handoff; that is SH14-03.


SH14-03 adds the atomic replay/live subscription tests. They verify both
possible event-loop orders at the handoff boundary, exact snapshot-before-live
byte order, multi-chunk live ordering, bounded slow-client disconnection, and
the RAW restorer's single input-only dtach attach with its stdout suppressed.
Buffer-only and transcript-enabled observer paths are both exercised.


SH14-04/05 cover the backend-selected SessionCoordinator path: dtach RAW_REPLAY
is prepared before attach (and gates a new unlogged launch), tmux remains
NATIVE, direct/unsupported strategies preserve the original stdout path, and
the runtime attach is invoked exactly once. These are automated regression
tests; MobaXterm reconnect, terminal display, resize and multi-client acceptance
remain manual SH14-06 checks.
