"""Backend-neutral transcript lifecycle orchestration.

Storage and byte-processing primitives remain in session_log. This service
owns recording preparation, PTY tap attachment, readiness, failure handling,
and archive policy without knowing which persistent runtime is in use.
"""

from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from .backends.base import PTYOutputTap, SessionHistory, SessionRuntime
from .models import LogSettings
from .session_log import (
    LogError,
    LogSpec,
    archive_session,
    log_status,
    mark_startup_failed,
    new_instance,
)


@dataclass(frozen=True, slots=True)
class Recording:
    session_name: str
    directory: Path
    settings: LogSettings


class TranscriptService:
    def __init__(self, *, ready_timeout: float = 10.0, poll_interval: float = 0.05):
        if ready_timeout <= 0 or poll_interval <= 0:
            raise ValueError("transcript readiness timings must be positive")
        self.ready_timeout = ready_timeout
        self.poll_interval = poll_interval

    def prepare(self, name: str, spec: LogSpec) -> Recording:
        return Recording(name, new_instance(spec, name), spec.settings)

    @staticmethod
    def gate_command(recording: Recording, launch: Sequence[str]) -> list[str]:
        argv = list(launch)
        if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise LogError("invalid session launch command")
        return [
            sys.executable, "-m", "ssh_hub_manager.session_log",
            "gate", str(recording.directory), "--", *argv,
        ]

    @staticmethod
    def recorder_command(recording: Recording) -> list[str]:
        settings = recording.settings
        return [
            sys.executable, "-m", "ssh_hub_manager.session_log",
            "record", str(recording.directory), str(settings.max_size_mib),
            str(settings.rotate_seconds), str(settings.retention_days),
        ]

    def start(
        self,
        recording: Recording,
        output_tap: PTYOutputTap,
        runtime: SessionRuntime,
    ) -> None:
        """Attach the recorder and release the launch gate only after readiness."""
        output_tap.attach(
            recording.session_name,
            recording.directory.name,
            self.recorder_command(recording),
        )
        deadline = time.monotonic() + self.ready_timeout
        ready = recording.directory / "ready"
        while not ready.is_file():
            if runtime.health(recording.session_name) is None:
                raise LogError("session runtime exited before transcript recorder became ready")
            if time.monotonic() >= deadline:
                raise LogError("terminal logger readiness timeout")
            time.sleep(self.poll_interval)

        status_file = recording.directory / "status"
        status = status_file.read_text(encoding="utf-8").strip() if status_file.is_file() else ""
        if status != "recording":
            raise LogError(f"terminal logger did not enter recording state: {status or 'unknown'}")

    @staticmethod
    def mark_failed(recording: Recording, detail: str) -> None:
        try:
            mark_startup_failed(recording.directory, detail)
        except (OSError, LogError):
            # Startup failure reporting must not mask the original exception.
            pass

    @staticmethod
    def status(spec: LogSpec, name: str) -> tuple[tuple[str, str], ...]:
        return log_status(spec, name)

    def archive(
        self,
        name: str,
        spec: LogSpec,
        *,
        runtime: SessionRuntime,
        output_tap: PTYOutputTap | None,
        history: SessionHistory | None,
        clear_history: bool = True,
        clear_screen: bool = False,
    ) -> tuple[Path, ...]:
        """Rotate stored bytes and, when safe, clear only the matching live pane."""
        if clear_screen and not clear_history:
            raise LogError("clear_screen requires clear_history")

        tap_id = None
        if clear_history and runtime.health(name) is not None:
            if output_tap is None:
                raise LogError("runtime has no PTY output tap; use --no-clear")
            tap_id = output_tap.active_id(name)
            if not tap_id or dict(self.status(spec, name)).get(tap_id) != "recording":
                raise LogError("active session has no healthy logger; archive with --no-clear")
            if history is None:
                raise LogError("runtime cannot clear terminal history; use --no-clear")

        paths = archive_session(spec, name)
        if tap_id is not None:
            history.clear_history(name, tap_id, clear_screen=clear_screen)
        return paths
