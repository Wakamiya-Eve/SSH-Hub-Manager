"""Backend-neutral contracts for persistent sessions and PTY output taps."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
import re
from typing import Callable, Protocol, Sequence


class BackendError(RuntimeError):
    """Runtime backend unavailable or operation failed."""


def validate_session_name(name: str) -> str:
    """Validate the backend-neutral logical session identifier."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}", name):
        raise BackendError("session name must contain 1-64 safe ASCII characters")
    return name


@dataclass(frozen=True, slots=True)
class SessionState:
    name: str
    attached_clients: int
    logging_enabled: bool | None = None


class TerminalRestoreMode(str, Enum):
    """How a backend restores the current terminal view for a new client."""

    NATIVE = "native"
    RAW_REPLAY = "raw_replay"
    UNSUPPORTED = "unsupported"


class TerminalAttachRestorer(Protocol):
    """Per-client terminal restoration strategy around one live runtime attach.

    The strategy restores only the incoming client's view. It must not inject
    replay bytes into the shared PTY or otherwise alter other attached clients.
    For a connection that proceeds to interactive mode, the live_attach
    callback is invoked exactly once. Native and unsupported strategies attach
    directly; RAW_REPLAY strategies may first replay bounded current-session
    output.
    """

    mode: TerminalRestoreMode

    def prepare(self, name: str) -> None:
        """Ensure any backend-specific restore source is ready for this session."""
        ...

    def gate_launch(self, name: str, launch: Sequence[str]) -> Sequence[str]:
        """Wrap a new session's launch until its restore source is ready."""
        ...

    def attach(self, name: str, live_attach: Callable[[int | None], int]) -> int:
        """Restore this client's view, then perform the normal runtime attach."""
        ...


@dataclass(frozen=True, slots=True)
class DirectTerminalAttachRestorer:
    """Direct attach for native-restoring or unsupported backends; never replays."""

    mode: TerminalRestoreMode

    def __post_init__(self) -> None:
        if not isinstance(self.mode, TerminalRestoreMode):
            raise TypeError("mode must be a TerminalRestoreMode")
        if self.mode is TerminalRestoreMode.RAW_REPLAY:
            raise ValueError("RAW_REPLAY requires a replay-capable adapter")

    def prepare(self, name: str) -> None:
        """Direct attach strategies require no observer or restore preparation."""
        return None

    def gate_launch(self, name: str, launch: Sequence[str]) -> Sequence[str]:
        """Direct attach strategies do not gate the initial command."""
        return list(launch)

    def attach(self, name: str, live_attach: Callable[[int | None], int]) -> int:
        """Delegate once; native restoration remains owned by the runtime."""
        return live_attach(None)


class SessionRuntime(Protocol):
    """Persistent PTY lifecycle, independent of transcript storage."""

    def lifecycle_lock(self) -> AbstractContextManager[None]:
        """Serialize multi-step lifecycle operations across processes."""
        ...
    def ensure_session(
        self, name: str, launch: Callable[[], Sequence[str]], *,
        on_created: Callable[[], None] | None = None,
    ) -> bool:
        """Create once; run on_created under the lock and roll back if it raises."""
        ...
    def attach(self, name: str, *, stdout: int | None = None) -> int: ...
    def detach(self, name: str) -> None: ...
    def list_sessions(self) -> tuple[SessionState, ...]: ...
    def terminate(self, name: str) -> None: ...
    def health(self, name: str) -> SessionState | None: ...


class PTYOutputTap(Protocol):
    """Attach a byte-preserving consumer to a runtime's PTY output stream."""

    def attach(self, name: str, tap_id: str, command: Sequence[str]) -> None: ...
    def detach(self, name: str, tap_id: str | None = None) -> None: ...
    def active_id(self, name: str) -> str | None: ...


class SessionHistory(Protocol):
    """Optional runtime capability for clearing retained terminal history."""

    def clear_history(self, name: str, tap_id: str, *, clear_screen: bool = False) -> None: ...


# Compatibility name for callers that used the original persistence protocol.
SessionBackend = SessionRuntime
