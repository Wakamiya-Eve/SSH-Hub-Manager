# SSH Hub Manager

A small, script-oriented SSH workspace gateway for keeping outbound SSH shell sessions alive on an always-on Linux host while preserving target-native SFTP access for Windows clients such as MobaXterm.

> Status: SH-00 bootstrap and SH-01 implementation are complete. Live N2830/QWRT/GPU-13/GPU-14 connectivity checks remain pending deployment on the selected Hub node. The SSH gateway, persistent shell path, and SFTP subsystem relay are not implemented yet.

## SH-01 capabilities

- Python 3.11+ package and `ssh-hub` CLI entry point.
- Strict TOML configuration parsing and validation using the Python standard library.
- Immutable data models for targets, sessions, initialization profiles, session backends, and credential-provider configuration.
- Linux, OpenSSH client, ssh-keygen, and configured persistence-backend checks.
- Non-interactive SSH preflight with public-key authentication, strict host-key checking, timeouts, and no password prompts.
- pytest unit tests for config parsing, environment checks, preflight command construction, and CLI behavior.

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

## Development

```bash
pip install -e '.[dev]'
pytest
```

See [docs/DEVELOPMENT_PLAN.md](docs/DEVELOPMENT_PLAN.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Security and scope

- The public example config contains aliases only; it does not publish real private-network addresses, usernames, key paths, or credentials.
- Hub-local keys are the only implemented outbound credential mode. Each enabled `hub_local` target requires an explicit `identity_file`; the provider disables ambient SSH-agent use so it cannot accidentally consume a forwarded Windows agent. `forwarded_agent` is recognized as a reserved configuration type and reports as unsupported until SH-08.
- Host-key checking is enabled by default. Unknown or changed target keys must be verified and added by the operator.
- No listener, database, dashboard, or SSH channel gateway is implemented in SH-01.
- SFTP subsystem forwarding remains a mandatory core milestone, not replaced by browsing the Hub filesystem.

## License

No license has been selected yet. Until one is added, the repository should be treated as having no explicit open-source reuse license.
