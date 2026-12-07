# Tests

Planned test layers:

- Unit: config parsing, validation, target selection, credential-provider contract, backend interface.
- Integration: tmux persistence, outbound SSH preflight, SFTP subsystem byte-stream relay.
- Client compatibility: MobaXterm terminal attach and left-side SFTP operations.
- Reliability: client disconnect/reconnect, network interruption, target restart, Hub restart, log rotation.

SFTP relay tests must verify binary transparency and must not rely on a real GPU machine.
