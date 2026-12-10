# SH-15 — Identity-based independent persistent terminals

Status: SH15-01 through SH15-07 implementation and automated regression coverage committed; Armbian regression and SH15-08 MobaXterm acceptance pending.

## Goal

Each new frontend SSH transport creates one independent persistent shell. The
Session ID printed on first shell use is saved in the corresponding MobaXterm
profile username. Reconnecting with that ID resumes exactly that runtime.
The explicit `+shared` selector retains the legacy configured shared runtime.

**Compatibility change:** after SH15 is deployed, the bare username no longer
reattaches to the legacy shared runtime; it creates a new independent runtime.
To keep using the old shared shell, change the MobaXterm profile username to
`ssh-hub+shared` (or the actual configured gateway account plus `+shared`).
The old configured runtime is not renamed or migrated.

This milestone does not change SH-14 terminal restoration, the dtach observer,
RAW replay, or RAW/TXT transcript conversion.

## Identity contract

For a configured gateway account `ssh-hub` and configured Session
`n2830-default`:

| Frontend username | Mode | Runtime behavior |
|---|---|---|
| `ssh-hub` | CREATE | Generate a 128-bit random Session ID and a new runtime |
| `ssh-hub+<32 lowercase hex>` | RESUME | Attach only if that exact runtime already exists |
| `ssh-hub+shared` | SHARED | Use the legacy configured runtime name |

The ID is a locator, not an authentication credential. Public-key-only
authentication and the existing authorized_keys restrictions remain in force.
Anyone possessing an authorized key for the gateway account can select a
known Session ID; this release does not implement per-session owner ACLs.

A CREATE identity is generated once per authenticated frontend SSH transport,
so multiple Shell channels on the same transport select the same runtime.
Separate frontend SSH transports using the bare account create separate
runtimes. SFTP, Exec, forwarding and X11 routing continue to use the configured
Session and do not consume the persistent-shell identity.

## Runtime naming

A dynamic runtime is named:

`g-<first 10 hex chars of SHA256(configured-session)>-<32 hex Session ID>`

The result uses a 40-bit configured-session namespace prefix plus the full
128-bit Session ID. It is deterministic, valid under the existing backend
session-name contract, and at most 45 characters. The Hub rejects a configured
namespace collision at Gateway startup. With the default
`~/.local/state/ssh-hub-manager` state directory, the dtach master socket still
fits the conservative 100-byte path limit. The separate Replay control socket
uses the readable `r-<Runtime>` name when it fits; otherwise it uses a stable
160-bit SHA-256-derived filename. This keeps dynamic instances within the same
path budget without shortening Session IDs or changing `state_dir`. Existing
short names retain their previous Replay socket path. The legacy shared
runtime retains the configured Session name and is not migrated.

No database, background registry, or additional resident service is introduced.
The configured Session remains the source of target, profile, credential and
logging policy. Runtime name is used only for PTY lifecycle, Replay and transcript
storage.

## Strict resume

RESUME must never call create-on-missing. If the runtime is absent, the gateway
returns an explicit failure. It must not silently start a replacement shell,
because that would falsely imply that the previous process/environment survived.

CREATE and SHARED use the existing create-once coordinator behavior.

## Operator commands

The CLI accepts either a configured name (legacy shared runtime) or
`<configured-name>+<Session ID>` for dynamic instances:

```bash
.venv/bin/ssh-hub session-list
.venv/bin/ssh-hub session-status n2830-default+<Session-ID>
.venv/bin/ssh-hub session-log-status n2830-default+<Session-ID>
.venv/bin/ssh-hub session-archive n2830-default+<Session-ID> --no-clear
.venv/bin/ssh-hub session-detach n2830-default+<Session-ID>
.venv/bin/ssh-hub session-close n2830-default+<Session-ID>
```

## Milestones

- **SH15-01 — Identity contract:** mode semantics, high-entropy ID, runtime
  naming, CLI reference format, strict resume and compatibility boundaries.
- **SH15-02 — Gateway identity:** parse username during authentication, bind
  identity once to the frontend SSH transport (repeated callbacks cannot mint a
  new ID or switch usernames), display the assigned ID on CREATE. The automated
  test suite performs bounded local AsyncSSH public-key handshakes with
  usernames containing `+`. It tests authentication only; same-transport
  multi-channel behavior is covered by deterministic Gateway callback tests,
  avoiding shell-process and PTY teardown in the authentication test.
- **SH15-03 — Runtime mapping:** route Shell through the configured Session
  policy while selecting the mapped dynamic runtime. Multiple Shell channels
  on one frontend transport reuse its one runtime identity; new transports
  receive independent identities.
- **SH15-04 — Strict resume:** verify that an absent or dead Runtime is
  rejected without creating a replacement; verify that an existing Runtime is
  restored and attached exactly once.
- **SH15-05 — Transcript / Replay isolation:** per-Runtime Recorder,
  RAW/TXT files, current-view buffers and observer control sockets; concurrent
  observer startup is serialized by a private per-Runtime lock.
- **SH15-06 — CLI lifecycle management:** list, status, archive, log status,
  detach and close accept dynamic Session references without affecting peers.
- **SH15-07 — Automated regression:** concurrent same-identity channels and
  independent runtimes, startup-failure isolation, strict resume, shared
  compatibility, logging/Replay isolation, SFTP/Exec/Agent/forwarding
  non-regression, and invalid username rejection.
- **SH15-08 — MobaXterm acceptance:** create two profiles, save each assigned
  username, verify independent cwd/process/environment, disconnect and resume
  each, test gateway restart persistence, and verify explicit shared mode.

## Security and compatibility notes

The Session ID is not a second authentication factor. The authorized_keys file
continues to decide which public keys may connect. Since all authorized keys
currently share one Hub account, this release provides identity separation, not
multi-user authorization or private ownership. A future owner-ACL feature would
need a separately authenticated principal and an explicit authorization policy.

The gateway strips client-supplied identity variables before adding its own
transport-bound values. The trusted username and Session routing metadata are
passed only to the shell dispatcher; both Tmux and Dtach runtime environments
remove them before starting the persistent runtime or recorder.
