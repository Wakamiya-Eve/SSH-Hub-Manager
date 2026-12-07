# Tests

SH-01 unit tests cover:

- TOML parsing, relative-path resolution, defaults, references, and invalid values.
- Linux/Python/OpenSSH/session-backend dependency reporting.
- Non-interactive SSH command construction, strict host-key policy, local key permissions, timeout/error handling, and the reserved Agent provider state.
- CLI config-check, target listing, and preflight argument handling.

Run from the repository root:

```bash
pip install -e '.[dev]'
pytest -q
```

Future integration tests must cover tmux persistence and binary-clean SFTP subsystem relay. MobaXterm acceptance must include target-side directory listing, upload, download, rename, delete, and reconnect.
