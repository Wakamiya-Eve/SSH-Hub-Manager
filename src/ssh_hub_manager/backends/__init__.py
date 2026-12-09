"""Session runtime adapters and compatibility backend factory.

Concrete backend facades are imported lazily. This keeps the backend-neutral
contracts usable by SessionCoordinator without importing a facade which itself
depends on SessionCoordinator.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .base import (
    BackendError,
    DirectTerminalAttachRestorer,
    PTYOutputTap,
    SessionBackend,
    SessionHistory,
    SessionRuntime,
    SessionState,
    TerminalAttachRestorer,
    TerminalRestoreMode,
)
from ..models import SessionBackendConfig

if TYPE_CHECKING:
    from .dtach import DtachBackend
    from .tmux import TmuxBackend


def create_backend(
    config: SessionBackendConfig,
    state_dir: Path,
    *,
    require_running: bool = False,
) -> TmuxBackend | DtachBackend:
    """Create the compatibility facade for the configured runtime adapter."""
    if config.kind == "tmux":
        from .tmux import TmuxBackend

        return TmuxBackend(state_dir, config.command, require_running=require_running)
    if config.kind == "dtach":
        from .dtach import DtachBackend

        return DtachBackend(state_dir, config.command, require_running=require_running)
    raise BackendError(f"unsupported session backend: {config.kind}")


def __getattr__(name: str):
    """Preserve public facade imports without eager circular dependencies."""
    if name == "TmuxBackend":
        from .tmux import TmuxBackend

        return TmuxBackend
    if name == "DtachBackend":
        from .dtach import DtachBackend

        return DtachBackend
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "BackendError",
    "DirectTerminalAttachRestorer",
    "PTYOutputTap",
    "SessionBackend",
    "SessionHistory",
    "SessionRuntime",
    "SessionState",
    "TerminalAttachRestorer",
    "TerminalRestoreMode",
    "TmuxBackend",
    "DtachBackend",
    "create_backend",
]
