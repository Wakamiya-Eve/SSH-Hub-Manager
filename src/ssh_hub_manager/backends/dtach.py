"""Compatibility facade composing the dtach runtime, output observer and replay restorer."""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Sequence

from ..session_coordinator import SessionCoordinator
from ..session_log import LogError, LogSpec
from ..transcript_service import TranscriptService
from .base import BackendError, SessionState
from ..dtach_output import DtachPTYOutputTap
from ..terminal_replay import DtachRawReplayRestorer, DtachReplayBuffer
from .dtach_runtime import DtachSessionRuntime


class DtachBackend:
    """Backend facade parallel to TmuxBackend; no SSH policy lives here."""

    def __init__(
        self,
        state_dir: Path,
        command: str = "dtach",
        *,
        which=None,
        run=None,
        popen=None,
        require_running: bool = False,
        logger_ready_timeout: float = 10.0,
    ):
        runtime_kwargs = {"require_running": require_running}
        if which is not None:
            runtime_kwargs["which"] = which
        if run is not None:
            runtime_kwargs["run"] = run
        if popen is not None:
            runtime_kwargs["popen"] = popen
        self.runtime = DtachSessionRuntime(state_dir, command, **runtime_kwargs)
        self.output_tap = DtachPTYOutputTap(self.runtime)
        self.replay_buffer = DtachReplayBuffer(self.runtime, self.output_tap)
        self.terminal_restorer = DtachRawReplayRestorer(self.replay_buffer)
        self.transcripts = TranscriptService(ready_timeout=logger_ready_timeout)
        # dtach has no retained scrollback, so it intentionally omits SessionHistory.
        self.coordinator = SessionCoordinator(
            self.runtime,
            self.output_tap,
            self.transcripts,
            history=None,
            terminal_restorer=self.terminal_restorer,
            record_policy=self._record_policy,
        )

    def _record_policy(self, name: str, logging: bool) -> None:
        self.runtime.record_policy(name, logging, self.output_tap.active_id(name))

    @property
    def directory(self) -> Path:
        return self.runtime.directory

    @property
    def require_running(self) -> bool:
        return self.runtime.require_running

    @property
    def logger_ready_timeout(self) -> float:
        return self.transcripts.ready_timeout

    def ready(self) -> bool:
        return self.runtime.ready()

    def serve(self):
        return self.runtime.serve()

    def ensure_session(
        self,
        name: str,
        launch: Callable[[], Sequence[str]],
        *,
        log: LogSpec | None = None,
    ) -> bool:
        try:
            return self.coordinator.ensure_session(name, launch, log_spec=log)
        except LogError as exc:
            raise BackendError(str(exc)) from exc

    def attach(self, name: str) -> int:
        self.terminal_restorer.prepare(name)
        return self.terminal_restorer.attach(
            name,
            lambda stdout: self.runtime.attach(name, stdout=stdout),
        )

    def detach(self, name: str) -> None:
        self.runtime.detach(name)

    def list_sessions(self) -> tuple[SessionState, ...]:
        return self.runtime.list_sessions()

    def terminate(self, name: str, *, before_stop: Callable[[], None] | None = None) -> None:
        self.runtime.terminate(name, before_stop=before_stop)

    def health(self, name: str) -> SessionState | None:
        return self.runtime.health(name)

    def archive(
        self,
        name: str,
        log: LogSpec,
        *,
        clear_history: bool = False,
        clear_screen: bool = False,
    ):
        try:
            return self.coordinator.archive(
                name, log, clear_history=clear_history, clear_screen=clear_screen,
            )
        except LogError as exc:
            raise BackendError(str(exc)) from exc


__all__ = ["BackendError", "DtachBackend"]
