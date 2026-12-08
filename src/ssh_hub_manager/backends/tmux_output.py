"""tmux pipe-pane implementation of the backend-neutral PTY output tap."""

from __future__ import annotations

import shlex
from typing import Sequence

from .base import BackendError
from .tmux_runtime import TmuxSessionRuntime, validate_session_name


class TmuxPTYOutputTap:
    def __init__(self, runtime: TmuxSessionRuntime):
        self.runtime = runtime

    def attach(self, name: str, tap_id: str, command: Sequence[str]) -> None:
        validate_session_name(name)
        if not tap_id or any(ch in tap_id for ch in "\x00\r\n"):
            raise BackendError("invalid PTY output tap identifier")
        argv = list(command)
        if not argv or any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise BackendError("invalid PTY output tap command")
        pane = self.runtime.pane_id(name)
        self.runtime._control([
            "set-option", "-t", pane, "@ssh-hub-log-instance", tap_id,
        ])
        # pipe-pane parses a shell command and expands tmux formats.
        shell_command = shlex.join(argv).replace("#", "##")
        self.runtime._control(["pipe-pane", "-O", "-t", pane, shell_command])

    def detach(self, name: str, tap_id: str | None = None) -> None:
        validate_session_name(name)
        pane = self.runtime.pane_id(name)
        if tap_id is not None and self.active_id(name) != tap_id:
            raise BackendError("PTY output tap identity changed")
        # Omitting the shell command closes the pipe; the recorder sees EOF.
        self.runtime._control(["pipe-pane", "-t", pane])

    def active_id(self, name: str) -> str | None:
        validate_session_name(name)
        pane = self.runtime.pane_id(name)
        value = (self.runtime._control([
            "show-options", "-t", pane, "-qv", "@ssh-hub-log-instance",
        ]) or "").strip()
        return value or None

    def clear_history(self, name: str, tap_id: str, *, clear_screen: bool = False) -> None:
        validate_session_name(name)
        pane = self.runtime.pane_id(name)
        if self.active_id(name) != tap_id:
            raise BackendError("active session has no matching PTY output tap")
        self.runtime._control(["clear-history", "-t", pane])
        if clear_screen:
            # Explicit operator opt-in; callers must ensure the shell is idle.
            self.runtime._control(["send-keys", "-t", pane, "C-l"])
