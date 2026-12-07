"""Minimal persistence contract; callers supply the outbound process argv."""

from dataclasses import dataclass
from typing import Callable, Protocol, Sequence


class BackendError(RuntimeError):
    """Backend unavailable or operation failed."""


@dataclass(frozen=True, slots=True)
class SessionState:
    name: str
    attached_clients: int


class SessionBackend(Protocol):
    def ensure_session(self, name: str, launch: Callable[[], Sequence[str]]) -> bool:
        """Create once, returning True only if a new session was created."""
        ...
    def attach(self, name: str) -> int: ...
    def detach(self, name: str) -> None: ...
    def list_sessions(self) -> tuple[SessionState, ...]: ...
    def terminate(self, name: str) -> None: ...
    def health(self, name: str) -> SessionState | None: ...
