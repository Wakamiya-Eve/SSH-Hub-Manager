"""Coordinates persistent session creation and transcript lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Sequence

if TYPE_CHECKING:
    from .backends.base import PTYOutputTap, SessionHistory, SessionRuntime
from .session_log import LogError, LogSpec
from .transcript_service import Recording, TranscriptService


class SessionCoordinator:
    """Owns the ordered lifecycle spanning a runtime and optional transcript."""

    def __init__(
        self,
        runtime: SessionRuntime,
        output_tap: PTYOutputTap | None = None,
        transcripts: TranscriptService | None = None,
        *,
        history: SessionHistory | None = None,
    ):
        self.runtime = runtime
        self.output_tap = output_tap
        self.transcripts = transcripts or TranscriptService()
        self.history = history

    def ensure_session(
        self,
        name: str,
        launch: Callable[[], Sequence[str]],
        *,
        log_spec: LogSpec | None = None,
    ) -> bool:
        recording: Recording | None = None

        def build_launch() -> list[str]:
            nonlocal recording
            argv = list(launch())
            if log_spec is None:
                return argv
            recording = self.transcripts.prepare(name, log_spec)
            return self.transcripts.gate_command(recording, argv)

        def after_create() -> None:
            if recording is not None:
                if self.output_tap is None:
                    raise LogError("runtime has no PTY output tap for transcript logging")
                self.transcripts.start(recording, self.output_tap, self.runtime)

        try:
            return self.runtime.ensure_session(
                name, build_launch, on_created=after_create,
            )
        except Exception as exc:
            if recording is not None:
                self.transcripts.mark_failed(
                    recording, f"{type(exc).__name__}: {exc}",
                )
            raise

    def open_session(
        self,
        name: str,
        launch: Callable[[], Sequence[str]],
        *,
        log_spec: LogSpec | None = None,
    ) -> int:
        self.ensure_session(name, launch, log_spec=log_spec)
        # Attach only after ensure + recorder readiness have completed.
        return self.runtime.attach(name)

    def archive(
        self,
        name: str,
        spec: LogSpec,
        *,
        clear_history: bool = True,
        clear_screen: bool = False,
    ):
        # Serialize archive against create, detach and terminate operations.
        with self.runtime.lifecycle_lock():
            return self.transcripts.archive(
                name,
                spec,
                runtime=self.runtime,
                output_tap=self.output_tap,
                history=self.history,
                clear_history=clear_history,
                clear_screen=clear_screen,
            )

    def log_status(self, spec: LogSpec, name: str):
        return self.transcripts.status(spec, name)
