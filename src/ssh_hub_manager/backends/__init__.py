"""Session runtime adapters and compatibility backend factory."""

from pathlib import Path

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
from .tmux import TmuxBackend
from .dtach import DtachBackend
from ..models import SessionBackendConfig


def create_backend(
    config: SessionBackendConfig,
    state_dir: Path,
    *,
    require_running: bool = False,
) -> TmuxBackend | DtachBackend:
    """Create the compatibility facade for the configured runtime adapter."""
    if config.kind == "tmux":
        return TmuxBackend(state_dir, config.command, require_running=require_running)
    if config.kind == "dtach":
        return DtachBackend(state_dir, config.command, require_running=require_running)
    raise BackendError(f"unsupported session backend: {config.kind}")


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
