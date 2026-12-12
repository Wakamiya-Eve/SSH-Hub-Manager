"""Coordinates persistent session creation and transcript lifecycle."""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Sequence

from .backends.base import (
    DirectTerminalAttachRestorer,
    TerminalAttachRestorer,
    TerminalRestoreMode,
)

if TYPE_CHECKING:
    from .backends.base import PTYOutputTap, SessionHistory, SessionRuntime
from .backends.base import BackendError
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
        terminal_restorer: TerminalAttachRestorer | None = None,
        record_policy: Callable[[str, bool], None] | None = None,
    ):
        self.runtime = runtime
        self.output_tap = output_tap
        self.transcripts = transcripts or TranscriptService()
        self.history = history
        self.record_policy = record_policy
        self.terminal_restorer = terminal_restorer or DirectTerminalAttachRestorer(
            TerminalRestoreMode.UNSUPPORTED
        )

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
                return list(self.terminal_restorer.gate_launch(name, argv))
            recording = self.transcripts.prepare(name, log_spec)
            return self.transcripts.gate_command(recording, argv)

        def after_create() -> None:
            if recording is not None:
                if self.output_tap is None:
                    raise LogError("runtime has no PTY output tap for transcript logging")
                self.transcripts.start(recording, self.output_tap, self.runtime)
            # For dtach this starts or reuses the shared observer and waits for
            # its replay control socket before the initial launch gate opens.
            self.terminal_restorer.prepare(name)
            if self.record_policy is not None:
                self.record_policy(name, log_spec is not None)

        try:
            created = self.runtime.ensure_session(
                name, build_launch, on_created=after_create,
            )
            if not created:
                # Existing sessions do not run the post-create hook. Start
                # buffer-only observation on first attach when no logger exists.
                self.terminal_restorer.prepare(name)
            return created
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
        on_ready: Callable[[], None] | None = None,
    ) -> int:
        self.ensure_session(name, launch, log_spec=log_spec)
        # A caller may announce a newly assigned identity only after the
        # runtime and its restore source are ready, but before interactive
        # attach blocks this process.
        if on_ready is not None:
            on_ready()
        # The selected adapter owns per-client restoration. The callback
        # performs exactly one runtime attach; RAW_REPLAY may suppress its
        # stdout while the observer stream supplies the ordered display bytes.
        return self.terminal_restorer.attach(
            name,
            lambda stdout: self.runtime.attach(name, stdout=stdout),
        )

    def attach_existing_session(self, name: str) -> int:
        """Attach to an existing runtime without creating a replacement."""
        if self.runtime.health(name) is None:
            raise BackendError(
                f"persistent session does not exist; refusing to create a replacement: {name}"
            )
        self.terminal_restorer.prepare(name)
        return self.terminal_restorer.attach(
            name,
            lambda stdout: self.runtime.attach(name, stdout=stdout),
        )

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
