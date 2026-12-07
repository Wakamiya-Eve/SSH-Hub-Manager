"""Persistence backend selection."""

from pathlib import Path

from .base import BackendError, SessionBackend, SessionState
from .tmux import TmuxBackend
from ..models import SessionBackendConfig


def create_backend(config: SessionBackendConfig, state_dir: Path) -> SessionBackend:
    if config.kind == "tmux":
        return TmuxBackend(state_dir, config.command)
    raise BackendError(f"unsupported session backend: {config.kind}")
