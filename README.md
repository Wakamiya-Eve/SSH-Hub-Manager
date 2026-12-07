# SSH Hub Manager

A small, script-oriented SSH workspace gateway for keeping outbound SSH sessions alive on an always-on Linux node while preserving a normal SSH/SFTP workflow from Windows clients such as MobaXterm.

> Project status: repository bootstrap and architecture planning. No production gateway or session manager is implemented yet.

## Goals

- Run on a general-purpose Linux host (initial deployment target: an Armbian box).
- Keep outbound SSH shell connections alive on the Hub when the Windows client sleeps or shuts down.
- Expose a target-specific logical SSH endpoint on the Hub. A Windows SSH client connects to that endpoint as if it were opening a normal target session.
- Dispatch interactive shell requests to a persistent session on the Hub.
- Dispatch SFTP subsystem requests through a separate outbound SSH/SFTP connection to the real target, so the SFTP browser sees the target filesystem rather than the Hub filesystem.
- In the first implementation, authenticate from the Hub to targets with keys stored on the Hub.
- Define a credential-provider boundary for a later Windows SSH Agent Forwarding implementation.
- Keep target definitions, initialization profiles, session backend selection, and logging policy configurable and independent of the example machines.

## Core architecture

The gateway terminates the incoming SSH connection on the Hub and creates a separate outbound SSH connection to the selected target:

- **Shell channel:** a session backend on the Hub (tmux first) owns the outbound `ssh -tt` process. Detaching or losing the Windows client does not terminate that Hub-side session.
- **SFTP subsystem:** the gateway starts `ssh -T -s <target> sftp` and relays the subsystem byte stream. SFTP is on-demand and independent of the persistent shell.
- **Credentials:** phase one uses Hub-local private keys and strict target host-key verification. The Windows Agent provider is reserved behind an interface; it is not required for phase-one operation.
- **Persistence backend:** tmux is the first backend, selected by configuration. The core should not hard-code Debian/Armbian package names or assume tmux is the only possible backend.

This is an SSH application-layer gateway, not a transparent TCP tunnel. The Windows client authenticates the Hub's SSH host key; the Hub separately authenticates and verifies the target. This termination point is necessary to keep the outbound shell alive independently of Windows.

## Initial test targets

The first deployment will use one selected Armbian Hub node and these targets:

- N2830 — primary Linux target
- QWRT — LAN/router integration target
- GPU-13 and GPU-14 — remote Linux targets

These are test fixtures only. No IP address, username, key path, or other machine-specific value belongs in the project defaults.

## Repository layout

```text
config/                 Example and local configuration
docs/                   Architecture and development plan
src/ssh_hub_manager/    Small Python control-plane package
  backends/             Pluggable persistence backends (tmux first)
  gateway/              SSH channel dispatch and protocol relay
scripts/                Host setup and operational scripts
deploy/systemd/          Example service units
tests/                  Unit and integration tests
```

## Design constraints

- Prefer OpenSSH, tmux, systemd, and the Python standard library over a large framework.
- No database, web dashboard, container runtime, or orchestration layer in the initial scope.
- Do not expose the gateway listener to the public Internet by default; bind it to a trusted LAN/EasyTier address and use key-based client authentication.
- Do not log SFTP protocol payloads. Shell output logs must be permission-restricted because they may contain sensitive operational data.
- Do not silently replay commands after a target connection fails.
- A Hub reboot or a Hub-to-target network outage ends the current downstream SSH process. Automatic recovery may create a new shell and re-run initialization, but cannot resurrect an arbitrary process unless the target itself provides persistence.

## Development plan

See [docs/DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## License

No license has been selected yet. Until one is added, the repository should be treated as having no explicit open-source reuse license.
