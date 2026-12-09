"""Small bounded byte buffer for dtach's current-session terminal output."""

from __future__ import annotations

import re

DEFAULT_REPLAY_BUFFER_BYTES = 256 * 1024
MIN_REPLAY_BUFFER_BYTES = 8
MAX_REPLAY_BUFFER_BYTES = 4 * 1024 * 1024

REPLAY_PROTOCOL_MAGIC = b"SHR1"
REPLAY_REQUEST_PING = b"PING"
REPLAY_REQUEST_SNAPSHOT = b"SNAP"
REPLAY_REQUEST_LIVE = b"LIVE"

# Ordinary-shell clear/reset sequences. This is deliberately not a VT parser.
_CLEAR_SEQUENCE = re.compile(
    rb"\x1b\[H\x1b\[2J|\x1b\[2J\x1b\[H|\x1b\[2J|\x1bc"
)


class BoundedReplayBuffer:
    """Keep only a bounded tail of raw PTY bytes since the latest clear/reset."""

    def __init__(self, max_bytes: int = DEFAULT_REPLAY_BUFFER_BYTES):
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not MIN_REPLAY_BUFFER_BYTES <= max_bytes <= MAX_REPLAY_BUFFER_BYTES
        ):
            raise ValueError(
                f"replay buffer size must be between {MIN_REPLAY_BUFFER_BYTES} "
                f"and {MAX_REPLAY_BUFFER_BYTES} bytes"
            )
        self.max_bytes = max_bytes
        self._data = bytearray()

    def append(self, data: bytes | bytearray | memoryview) -> None:
        """Append raw bytes, dropping pre-clear data and enforcing the hard cap."""
        chunk = bytes(data)
        if not chunk:
            return

        combined = bytes(self._data) + chunk
        clear_matches = tuple(_CLEAR_SEQUENCE.finditer(combined))
        if clear_matches:
            combined = combined[clear_matches[-1].start():]

        if len(combined) > self.max_bytes:
            combined = combined[-self.max_bytes:]
        self._data = bytearray(combined)

    def snapshot(self) -> bytes:
        """Return an immutable copy of the currently retained raw bytes."""
        return bytes(self._data)

    def __len__(self) -> int:
        return len(self._data)
