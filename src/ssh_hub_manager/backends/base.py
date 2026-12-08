"""Backend-neutral contracts for persistent sessions and PTY output taps."""

from __future__ import annotations

from contextlib import AbstractContextManager
from dataclasses import dataclass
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
    def attach(self, name: str) -> int: ...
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
