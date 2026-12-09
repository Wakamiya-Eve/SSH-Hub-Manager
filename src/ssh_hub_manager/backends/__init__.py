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


def _load_backend(name: str):
    """Resolve a public backend facade lazily, honoring module-level overrides."""
    backend = globals().get(name)
    if backend is not None:
        return backend

    if name == "TmuxBackend":
        from .tmux import TmuxBackend

        backend = TmuxBackend
    elif name == "DtachBackend":
        from .dtach import DtachBackend

        backend = DtachBackend
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    # Cache the facade just as a normal eager package export would. Tests and
    # embedding applications can still replace this module attribute.
    globals()[name] = backend
    return backend


def create_backend(
    config: SessionBackendConfig,
    state_dir: Path,
    *,
    require_running: bool = False,
) -> TmuxBackend | DtachBackend:
    """Create the compatibility facade for the configured runtime adapter."""
    if config.kind == "tmux":
        backend_type = _load_backend("TmuxBackend")
    elif config.kind == "dtach":
        backend_type = _load_backend("DtachBackend")
    else:
        raise BackendError(f"unsupported session backend: {config.kind}")

    return backend_type(
        state_dir, config.command, require_running=require_running
    )


def __getattr__(name: str):
    """Preserve public facade imports without eager circular dependencies."""
    return _load_backend(name)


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
