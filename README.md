# SSH Hub Manager

A small, script-oriented SSH workspace gateway for keeping outbound SSH shell sessions alive on an always-on Linux host while preserving target-native SFTP access for Windows clients such as MobaXterm.

> Status: SH-00 through SH-13 code is implemented. SH-12 passed its N2830 live dtach test and full pytest (164 passed). SH-13 adds the AsyncSSH channel gateway; N2830 pytest and live Windows/MobaXterm acceptance are pending. No SH-13 deployment acceptance is claimed.

## SH-01 capabilities

- Python 3.11+ package and `ssh-hub` CLI entry point.
- Strict TOML configuration parsing and validation using the Python standard library.
- Immutable data models for targets, sessions, initialization profiles, session backends, and credential-provider configuration.
- Linux, OpenSSH client, ssh-keygen, and configured persistence-backend checks.
- Non-interactive SSH preflight with public-key authentication, strict host-key checking, timeouts, and no password prompts.
- pytest unit tests for config parsing, environment checks, preflight command construction, and CLI behavior.

## SH-02 outbound SSH foundation

- Target aliases resolve exclusively through structured TOML configuration; no implicit ~/.ssh/config or ProxyJump behavior.
- `transport.build_target_command(config, target_name, mode=...)` shares the same trust and credential policy across preflight, shell, exec and SFTP command construction. Shell process lifecycle is implemented in SH-03/04; SFTP relay in SH-05.
- Host-key verification is mandatory, with global or per-target known_hosts files. No automatic acceptance or update of unknown keys.
- The local key must be a readable regular file owned by the runtime account with no group/other permissions. known_hosts must be readable, owned by root or the runtime account and not group/other writable.
- Only unattended key authentication is supported in phase one. Encrypted keys that need a passphrase will fail in BatchMode; no fallback to passwords or a forwarded agent.

## SH-03 persistence backend

The `SessionRuntime` contract is implemented by parallel `TmuxBackend` and `DtachBackend` adapters. Both implement create-once, attach, detach, list, terminate and health. Backend selection is configuration-driven; existing sessions attach without rebuilding their launch command. Health means runtime session presence, not an SSH authentication guarantee. No automatic reconnect or command replay is implemented.

## SH-04 persistent shell gateway

A logical session can expose an optional `listen_port`, unique within the config. The same target can have separate plain and initialized sessions. The legacy listener used native OpenSSH and a fixed ForceCommand. SH-13 replaces the active listener path with the AsyncSSH channel gateway; both paths continue to dispatch into the same persistent backend. The target sees a downstream connection from the Hub, not the Windows endpoint. Tmux provides Hub-side terminal multiplexing; dtach passes the client PTY through without tmux terminal emulation.

Local controls (run as the Hub runtime user):

```bash
ssh-hub session-open n2830-default
ssh-hub session-list
ssh-hub session-detach n2830-default
ssh-hub session-close n2830-default
```

See [docs/CHANNEL_GATEWAY.md](docs/CHANNEL_GATEWAY.md) for the current native channel gateway and [docs/SHELL_GATEWAY.md](docs/SHELL_GATEWAY.md) for the retained legacy listener. See [docs/DTACH_BACKEND.md](docs/DTACH_BACKEND.md) for dtach behavior, version constraints and acceptance. SH-05 adds native SFTP to the same logical endpoint; MobaXterm acceptance remains pending.

## SH-10 SSH Exec forwarding

One-shot SSH exec requests (including Remote Monitoring probes) are forwarded to the configured target through the same strict outbound SSH transport. The original command is passed unchanged as a single argument; the Hub does not execute it locally or attach a persistent session. PTY allocation follows the inbound SSH channel request. The downstream OpenSSH process inherits the SSH channel streams and returns the target command's exit status.

## SH-05 SFTP relay

The SH-13 AsyncSSH listener accepts the SFTP subsystem and dispatches it through the existing SH-05 binary relay. The legacy sshd listener instructions remain for rollback. Shell and SFTP share a configured endpoint and target, but use independent outbound SSH processes. SFTP does not enter tmux and is not recorded in terminal logs. See [docs/SFTP_GATEWAY.md](docs/SFTP_GATEWAY.md) for protocol boundaries and deferred acceptance.

## SH-06 terminal logging

Managed shell sessions record terminal output when `logging = true`. The recorder starts before outbound SSH, archives raw bytes and best-effort text on rotation and EOF, and supports per-instance logs, size/time rotation and retention. Run `ssh-hub session-archive NAME` to archive and clear tmux scrollback, `--no-clear` to archive only, or `--clear-screen` to also send Ctrl-L at an idle tmux shell. Dtach has no retained scrollback, so its default archive is storage-only and `--clear-screen` is unsupported. `ssh-hub session-log-status NAME` reports the recorder's last state. See [docs/LOGGING.md](docs/LOGGING.md). SFTP never enters the recorder.

## SH-07 systemd deployment

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for bootstrap, reviewable service bundle rendering, firewall and operations. The foreground tmux server is separate from the AsyncSSH channel-gateway services. Managed dtach mode uses per-session transient systemd user services for masters and recorders, outside the gateway cgroup; it requires dtach 0.9 and user lingering. Manual mode remains available.

## SH-08 Windows Agent Forwarding

Select `credential_provider = "forwarded_agent"` for an agent target. Connect with `ssh -A`; its listener permits agent forwarding only. Live socket references are registered per session, not private keys. Existing downstream shells can be attached without a live agent; new authentication requires one. See [docs/AGENT_FORWARDING.md](docs/AGENT_FORWARDING.md) for refresh and expiry behavior.

## SH-13 native SSH channel gateway

The active listener uses AsyncSSH to map session, TCP-forwarding and StreamLocal channels to the configured target. Shell still uses SessionCoordinator and the selected tmux/dtach runtime; Exec and SFTP continue to use the existing OpenSSH relays. The gateway supports direct TCP (including -L/-D/-W), reverse TCP (-R), StreamLocal forwarding and untrusted X11 forwarding. Target-side SSH authorization and strict known_hosts verification remain in force. See [docs/CHANNEL_GATEWAY.md](docs/CHANNEL_GATEWAY.md) for the channel matrix, deployment, limitations and acceptance steps.

## SH-16 optional local Dashboard and API

[Armbian / systemd 部署与实机验收](docs/SH16_DEPLOYMENT.md) · [Dashboard 技术说明](docs/SH16_DASHBOARD.md)

Install with `pip install -e '.[dashboard]'` or use `.[dashboard,dev]` for API tests.
Run `ssh-hub --config /path/to/config.toml dashboard-serve` as the dtach Hub account.
Set `SSH_HUB_DASHBOARD_TOKEN` to a random secret of at least 32 printable non-space
ASCII characters. Supply it in the `Authorization: Bearer <token>` header on every
API request. Anyone with the token and access to the listener can close sessions and
read transcripts. Keep it out of URLs, repository files and logs.

The JSON API listens on `127.0.0.1:8780`. For remote access, forward the port
through the management SSH connection to the Hub. Browser requests must use the
same local origin. The CLI and SSH Gateway can run without the dashboard extra.

Open `http://127.0.0.1:8780/` through the tunnel and enter the token. Only the
page and its three static assets load anonymously. The panel keeps the
token in page memory. Exiting the panel clears it and leaves SSH sessions alone.
Visible pages refresh session data every three seconds. Opening a TXT fetches
its preview on demand. The panel refreshes sessions and archives after each
operation. Use Refresh All to check delayed exports.

- Create starts a detached runtime from an eligible configured session. Save the
  returned SSH username or copy a connection command to resume it later.
- Detach disconnects all attached shell clients and preserves the runtime.
- Close terminates the shell. The dynamic ID expires. A shared name can start
  a fresh shell later. Check the archive result even when termination succeeds.

Detach and Close require confirmation. If a response is lost, check the refreshed
list before trying again. The panel never automatically resubmits a write.

The browser loads packaged HTML, CSS and ES modules directly. Development checks
can run separately from the Hub. Node.js and Chromium are optional test tools.

```bash
python -m pytest -q tests/test_dashboard_api.py
node --check src/ssh_hub_manager/dashboard/static/app.mjs
node --test tests/frontend/dashboard.test.mjs
# Optional on a workstation with Python Playwright and Chromium installed
python -m pytest -q tests/frontend/browser_check.py
```

The JavaScript tests use Node.js 18+ built-ins. The browser check routes requests
to TestClient with isolated fixtures and accepts an optional
`CHROMIUM_EXECUTABLE` path. It needs no live Gateway or management credentials.

| Method | Path | Result |
|---|---|---|
| GET | `/api/v1/configured-sessions` | Templates and creation eligibility |
| GET | `/api/v1/sessions` | Live runtimes including those with zero clients |
| POST | `/api/v1/sessions` | Send `{"configured_session":"<name>"}` to create a detached runtime |
| POST | `/api/v1/sessions/{ref}/detach` | Disconnect all attached clients |
| POST | `/api/v1/sessions/{ref}/close` | Stop the runtime and report archive status separately |
| GET | `/api/v1/logs` | Archived TXT metadata, optionally filtered by `session_id` |
| GET | `/api/v1/logs/{log_id}` | Text preview, byte size and truncation flag |

Use the returned `session_ref` and `log_id` as URL path components. After Close,
check both `runtime_closed` and `archive_status`. A pending or failed export can
accompany a successful shutdown. Render transcript content as plain text.

## Quick start

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]'
mkdir -p ~/.config/ssh-hub-manager
cp config/ssh-hub.example.toml ~/.config/ssh-hub-manager/config.toml
ssh-hub --config ~/.config/ssh-hub-manager/config.toml config-check
ssh-hub --config ~/.config/ssh-hub-manager/config.toml env-check
ssh-hub --config ~/.config/ssh-hub-manager/config.toml targets
```

Edit the copied config locally: enable the targets you want to test, set their actual host/user values, install Hub-side private keys, and populate the configured known_hosts file. Do not commit the local config or credentials.

Run connectivity checks from the intended Hub Linux node:

```bash
ssh-hub --config ~/.config/ssh-hub-manager/config.toml preflight
ssh-hub --config ~/.config/ssh-hub-manager/config.toml preflight --target gpu13
```

Preflight is non-interactive by design. It fails rather than prompting for passwords or accepting an unknown/changed host key. A successful result proves that the Hub can authenticate to the target and execute a harmless `true` command; it does not yet create a persistent session.

## Provision credentials on the Hub

Run as the actual account that will run the Hub. Prefer a dedicated Hub key authorized on each target, or explicitly install an existing authorized key. Never commit key files or real target configuration.

```bash
install -d -m 700 ~/.ssh/ssh-hub-manager
ssh-keygen -t ed25519 -f ~/.ssh/ssh-hub-manager/n2830
chmod 600 ~/.ssh/ssh-hub-manager/n2830
```

Authorize the public key on the target using an already trusted administrative connection. For unattended use, deliberately choose an appropriate dedicated key without an interactive passphrase, or defer encrypted-key support to a future credential provider. Verify each target's host key/fingerprint through a trusted independent channel before adding it to the chosen known_hosts file; for non-default ports use OpenSSH's `[host]:port` notation. Do not trust ssh-keyscan output alone. Set the file to mode 600 or 644, and use `known_hosts_file` under a target if it needs a different file. Keep key and trust files in operator-controlled directories.

## Development

```bash
pip install -e '.[dev]'
pytest
```

See [docs/DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Security and scope

- The public example config contains aliases only; it does not publish real private-network addresses, usernames, key paths, or credentials.
- Hub-local keys and forwarded-agent mode are implemented. Each enabled `hub_local` target requires an explicit private `identity_file` and disables ambient SSH-agent use. Agent targets require a live agent socket and may optionally select a public key file. No automatic private-key migration.
- Host-key checking is mandatory; setting strict_host_key_checking=false is rejected. Unknown or changed target keys must be verified and added by the operator.
- The optional dtach Dashboard reads local runtime state and TXT archives. SH-13 provides a dedicated AsyncSSH channel gateway; shell, SFTP and Exec remain separate lifecycles, while TCP and StreamLocal forwarding channels are mapped to the target. The legacy sshd ForceCommand listener remains available for rollback.
- SFTP subsystem forwarding remains a mandatory core milestone, not replaced by browsing the Hub filesystem.

## License

No license has been selected yet. Until one is added, the repository should be treated as having no explicit open-source reuse license.
