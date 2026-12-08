"""Session runtime adapters and compatibility backend factory."""

from pathlib import Path

from .base import (
    BackendError,
    PTYOutputTap,
    SessionBackend,
    SessionHistory,
    SessionRuntime,
    SessionState,
)
from .tmux import TmuxBackend
from ..models import SessionBackendConfig


def create_backend(
    config: SessionBackendConfig,
    state_dir: Path,
    *,
    require_running: bool = False,
) -> TmuxBackend:
    """Create the compatibility facade for the configured runtime adapter."""
    if config.kind == "tmux":
        return TmuxBackend(state_dir, config.command, require_running=require_running)
    raise BackendError(f"unsupported session backend: {config.kind}")


__all__ = [
    "BackendError",
    "PTYOutputTap",
    "SessionBackend",
    "SessionHistory",
    "SessionRuntime",
    "SessionState",
    "TmuxBackend",
    "create_backend",
]
