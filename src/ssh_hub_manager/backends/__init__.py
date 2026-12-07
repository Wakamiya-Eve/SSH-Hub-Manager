"""Persistence backend selection."""

from pathlib import Path

from .base import BackendError, SessionBackend, SessionState
from .tmux import TmuxBackend
from ..models import SessionBackendConfig


def create_backend(config: SessionBackendConfig, state_dir: Path, *, require_running: bool = False) -> SessionBackend:
    if config.kind == "tmux":
        return TmuxBackend(state_dir, config.command, require_running=require_running)
    raise BackendError(f"unsupported session backend: {config.kind}")
