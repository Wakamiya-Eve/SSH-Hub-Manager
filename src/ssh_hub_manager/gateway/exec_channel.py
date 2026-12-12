"""One frontend exec request and its independently owned target SSH channel."""

from __future__ import annotations

from collections.abc import Callable

import asyncssh


class ExecChannel(asyncssh.SSHClientSession[bytes]):
    """Relay channel data and control in wire order, including during SSH setup."""

    def __init__(self, frontend: asyncssh.SSHServerChannel[bytes]):
        self.frontend = frontend
        self.target: asyncssh.SSHClientChannel[bytes] | None = None
        self.ready = False
        self.closed = False
        self._pending: list[Callable[[asyncssh.SSHClientChannel[bytes]], None]] = []
        self._pending_bytes = 0
        self._input_paused = False
        self._output_paused = False

    def connection_made(self, chan: asyncssh.SSHClientChannel[bytes]) -> None:
        self.target = chan

    def session_started(self) -> None:
        # connection_made precedes the target's PTY and exec replies.
        assert self.target is not None
        if self.closed:
            self.target.close()
            return
        self.ready = True
        for operation in self._pending:
            operation(self.target)
        self._pending.clear()
        if self._pending_bytes >= 1024 * 1024 and not self._input_paused:
            self.frontend.resume_reading()
        self._pending_bytes = 0
        if self._output_paused:
            self.target.pause_reading()

    def _forward(
        self, operation: Callable[[asyncssh.SSHClientChannel[bytes]], None], size: int = 0,
    ) -> bool:
        if self.closed:
            return False
        if self.ready:
            assert self.target is not None
            # SSH requests can follow stdin EOF (e.g. interrupt a long-running command).
            operation(self.target)
        else:
            # SSH controls consume no channel window. Bound them independently
            # of the normal byte-based backpressure while authentication runs.
            if len(self._pending) >= 8192:
                self.closed = True
                self._pending.clear()
                self.frontend.exit(255)
                return False
            self._pending.append(operation)
            self._pending_bytes += size
            if size and self._pending_bytes >= 1024 * 1024:
                self.frontend.pause_reading()
        return True

    def write(self, data: bytes) -> None:
        self._forward(lambda target: target.write(data), len(data))

    def write_eof(self) -> None:
        self._forward(lambda target: target.write_eof())

    def signal(self, name: str) -> None:
        self._forward(lambda target: target.send_signal(name))

    def resize(self, size: tuple[int, int, int, int]) -> None:
        self._forward(lambda target: target.change_terminal_size(*size))

    def send_break(self, msec: int) -> bool:
        # Acknowledge dispatch only with a target handle. AsyncSSH sends BREAK
        # without requesting an acknowledgement from the target.
        if not self.ready:
            return False
        return self._forward(lambda target: target.send_break(msec))

    def set_output_paused(self, paused: bool) -> None:
        self._output_paused = paused
        if self.ready and self.target is not None:
            if paused:
                self.target.pause_reading()
            else:
                self.target.resume_reading()

    def pause_writing(self) -> None:
        self._input_paused = True
        self.frontend.pause_reading()

    def resume_writing(self) -> None:
        self._input_paused = False
        self.frontend.resume_reading()

    def data_received(self, data: bytes, datatype: int | None) -> None:
        if not self.closed:
            self.frontend.write(data, datatype)

    def eof_received(self) -> bool:
        if not self.closed:
            self.frontend.write_eof()
        return True

    def connection_lost(self, exc: Exception | None) -> None:
        if self.ready and not self.closed and self.target is not None:
            signalled = self.target.get_exit_signal()
            status = self.target.get_exit_status()
            if signalled:
                self.frontend.exit_with_signal(*signalled)
            else:
                self.frontend.exit(status if status is not None else 255)
        self.closed = True
        self._pending.clear()
