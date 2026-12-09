"""Compatibility facade composing tmux runtime, PTY tap and transcript services.

New gateway code uses SessionCoordinator and SessionRuntime directly. This
facade preserves the original TmuxBackend methods for existing CLI callers
and integrations while keeping transcript policy out of the runtime adapter.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from ..session_coordinator import SessionCoordinator
from ..session_log import LogError, LogSpec
from ..transcript_service import TranscriptService
from .base import (
    BackendError,
    DirectTerminalAttachRestorer,
    SessionState,
    TerminalRestoreMode,
)
from .tmux_output import TmuxPTYOutputTap
from .tmux_runtime import TmuxSessionRuntime


class TmuxBackend:
    """Legacy-compatible adapter over the backend-neutral runtime contract."""

    def __init__(
        self,
        state_dir: Path,
        command: str = "tmux",
        *,
        which=shutil.which,
        run=subprocess.run,
        require_running: bool = False,
        logger_ready_timeout: float = 10.0,
    ):
        runtime_kwargs = {
            "which": which,
            "run": run,
            "require_running": require_running,
        }
        self.runtime = TmuxSessionRuntime(state_dir, command, **runtime_kwargs)
        self.output_tap = TmuxPTYOutputTap(self.runtime)
        self.terminal_restorer = DirectTerminalAttachRestorer(TerminalRestoreMode.NATIVE)
        self.transcripts = TranscriptService(ready_timeout=logger_ready_timeout)
        self.coordinator = SessionCoordinator(
            self.runtime,
            self.output_tap,
            self.transcripts,
            history=self.output_tap,
            terminal_restorer=self.terminal_restorer,
        )

    @property
    def directory(self) -> Path:
        return self.runtime.directory

    @property
    def socket(self) -> Path:
        return self.runtime.socket

    @property
    def config_file(self) -> Path:
        return self.runtime.config_file

    @property
    def prefix(self) -> list[str]:
        return self.runtime.prefix

    @property
    def require_running(self) -> bool:
        return self.runtime.require_running

    @property
    def logger_ready_timeout(self) -> float:
        return self.transcripts.ready_timeout

    def _control(self, args: Sequence[str], *, allow_absent: bool = False):
        return self.runtime._control(args, allow_absent=allow_absent)

    def _env(self):
        return self.runtime._env()

    def serve(self):
        return self.runtime.serve()

    def ready(self) -> bool:
        return self.runtime.ready()

    def ensure_session(
        self,
        name: str,
        launch: Callable[[], Sequence[str]],
        *,
        log: LogSpec | None = None,
    ) -> bool:
        """Compatibility entry point; transcript orchestration lives in coordinator."""
        try:
            return self.coordinator.ensure_session(name, launch, log_spec=log)
        except LogError as exc:
            raise BackendError(str(exc)) from exc

    def attach(self, name: str) -> int:
        return self.terminal_restorer.attach(
            name,
            lambda stdout: self.runtime.attach(name, stdout=stdout),
        )

    def detach(self, name: str) -> None:
        self.runtime.detach(name)

    def list_sessions(self) -> tuple[SessionState, ...]:
        return self.runtime.list_sessions()

    def terminate(self, name: str) -> None:
        self.runtime.terminate(name)

    def health(self, name: str) -> SessionState | None:
        return self.runtime.health(name)

    def archive(
        self,
        name: str,
        log: LogSpec,
        *,
        clear_history: bool = True,
        clear_screen: bool = False,
    ):
        """Compatibility entry point; archive policy lives in TranscriptService."""
        try:
            return self.coordinator.archive(
                name, log, clear_history=clear_history, clear_screen=clear_screen,
            )
        except LogError as exc:
            raise BackendError(str(exc)) from exc


__all__ = ["BackendError", "TmuxBackend"]
