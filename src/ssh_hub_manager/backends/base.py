"""Minimal persistence contract; callers supply the outbound process argv."""

from dataclasses import dataclass
from typing import Callable, Protocol, Sequence
from pathlib import Path

from ..session_log import LogSpec


class BackendError(RuntimeError):
    """Backend unavailable or operation failed."""


@dataclass(frozen=True, slots=True)
class SessionState:
    name: str
    attached_clients: int


class SessionBackend(Protocol):
    def ensure_session(self, name: str, launch: Callable[[], Sequence[str]], *, log: LogSpec | None = None) -> bool:
        """Create once, returning True only if a new session was created."""
        ...
    def attach(self, name: str) -> int: ...
    def detach(self, name: str) -> None: ...
    def list_sessions(self) -> tuple[SessionState, ...]: ...
    def terminate(self, name: str) -> None: ...
    def health(self, name: str) -> SessionState | None: ...
    def archive(self, name: str, log: LogSpec, *, clear_history: bool = True,
                clear_screen: bool = False) -> tuple[Path, ...]: ...
