"""Read only completed TXT exports, including those of retired runtimes."""

import codecs
import os
import re
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from ..session_log import LogError

_RUNTIME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,63}")
_STAMP = r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z-[0-9a-f]{8}"
_INSTANCE = re.compile(_STAMP)
_TEXT = re.compile(_STAMP + r"\.txt")
PREVIEW_BYTES = 256 * 1024


def _private(info: os.stat_result) -> bool:
    return info.st_uid == os.geteuid() and not info.st_mode & 0o077


def _archive(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _private(info)


@contextmanager
def _directory(name: str | Path, parent: int | None = None):
    # Pin every component so a rename or symlink swap cannot redirect a read.
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if not _private(os.fstat(fd)):
            raise LogError("unsafe archive directory")
        yield fd
    finally:
        os.close(fd)


def _directories(parent: int, pattern: re.Pattern):
    for name in os.listdir(parent):
        if pattern.fullmatch(name):
            try:
                with _directory(name, parent) as fd:
                    yield name, fd
            except (FileNotFoundError, NotADirectoryError, PermissionError, LogError):
                continue


def list_archives(root: Path) -> list[dict]:
    """Read metadata only. Rotation can publish or prune entries during a scan."""
    rows = []
    try:
        with _directory(root) as base:
            for runtime, rfd in _directories(base, _RUNTIME):
                for instance, ifd in _directories(rfd, _INSTANCE):
                    for name in os.listdir(ifd):
                        if not _TEXT.fullmatch(name):
                            continue
                        try:
                            info = os.stat(name, dir_fd=ifd, follow_symlinks=False)
                            when = datetime.strptime(name.split("-")[0], "%Y%m%dT%H%M%S.%fZ")
                        except (FileNotFoundError, ValueError):
                            continue
                        if _archive(info):
                            rows.append(dict(
                                log_id=f"{runtime}:{instance}:{name}",
                                runtime_name=runtime, instance_id=instance, filename=name,
                                archived_at=when.replace(tzinfo=timezone.utc).isoformat(),
                                size_bytes=info.st_size,
                            ))
    except FileNotFoundError:
        return []
    return sorted(rows, key=lambda row: (row["filename"], row["log_id"]), reverse=True)


def read_archive(root: Path, log_id: str) -> dict:
    """Validate the selector again on every read, independent of any prior listing."""
    parts = log_id.split(":")
    if len(parts) != 3 or not all(
        pattern.fullmatch(part) for pattern, part in zip((_RUNTIME, _INSTANCE, _TEXT), parts)
    ):
        raise ValueError("invalid archive ID")
    runtime, instance, name = parts
    with _directory(root) as base, _directory(runtime, base) as rfd, _directory(instance, rfd) as ifd:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=ifd)
        try:
            info = os.fstat(fd)
            if not _archive(info):
                raise LogError("unsafe archive file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                data = stream.read(PREVIEW_BYTES + 1)
        finally:
            os.close(fd)
    truncated = len(data) > PREVIEW_BYTES
    # Leave off a partial UTF-8 character at the preview boundary.
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    return dict(log_id=log_id, size_bytes=info.st_size, truncated=truncated,
                text=decoder.decode(data[:PREVIEW_BYTES], final=not truncated))
