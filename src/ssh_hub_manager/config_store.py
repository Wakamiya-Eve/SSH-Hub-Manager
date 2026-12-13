"""Versioned local configuration. Writers never accept a raw document from HTTP."""

import fcntl
import os
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from .config import ConfigError, load_config, parse_config
from .gateway.session_identity import validate_runtime_namespaces
from .models import HubConfig

if TYPE_CHECKING:
    from tomlkit.toml_document import TOMLDocument


class StaleRevision(Exception):
    """Read the current version before submitting another edit."""


class Conflict(Exception):
    """An edit is incompatible with the current configuration or runtime."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    config: HubConfig
    revision: str


@dataclass(frozen=True, slots=True)
class Action:
    session: str
    action: str
    listen_port: int | None


@dataclass(frozen=True, slots=True)
class Mutation:
    name: str
    actions: tuple[Action, ...] = ()
    created: bool = False


@dataclass(frozen=True, slots=True)
class CommitResult:
    snapshot: Snapshot
    mutation: Mutation


class Change(Protocol):
    def apply(self, document: "TOMLDocument", config: HubConfig) -> Mutation: ...


def read(path: Path) -> Snapshot:
    source = path.expanduser().resolve(strict=False)
    data = source.read_bytes()
    return Snapshot(parse_config(data, source), sha256(data).hexdigest())


def _private(info: os.stat_result) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
            info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise OSError("expected a private runtime-owned regular file")


@contextmanager
def config_lock(path: Path, *, exclusive: bool = False, nonblocking: bool = False):
    """The lock inode stays put across replacements. Always take it before runtime locks."""
    parent = path.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or
            info.st_mode & 0o022 or parent.resolve() != parent.absolute()):
        if not exclusive:
            # Read-only, externally managed installations cannot use this writer.
            yield
            return
        raise OSError("unsafe configuration directory")
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        _private(os.fstat(fd))
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB if nonblocking else mode)
        yield
    finally:
        os.close(fd)


def _original(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _private(os.fstat(fd))
        return stream.read()


@contextmanager
def _staged(path: Path, data: bytes):
    fd, name = tempfile.mkstemp(dir=path.parent, prefix="." + path.name + ".")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            os.fchmod(fd, 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_write(path: Path, expected: str) -> None:
    """Reject an unsafe publication destination before an external side effect."""
    path = path.expanduser().absolute()
    with config_lock(path, exclusive=True):
        if sha256(_original(path)).hexdigest() != expected:
            raise StaleRevision
        backup = path.with_name(path.name + ".bak")
        if os.path.lexists(backup):
            _private(backup.lstat())


def commit(path: Path, expected: str, change: Change) -> CommitResult:
    """Apply a typed edit under a cross-process lease. No network I/O inside the lock."""
    import tomlkit
    from tomlkit.exceptions import TOMLKitError

    path = path.expanduser().absolute()
    backup = path.with_name(path.name + ".bak")
    with config_lock(path, exclusive=True):
        old = _original(path)
        if sha256(old).hexdigest() != expected:
            raise StaleRevision
        config = parse_config(old, path)
        try:
            doc = tomlkit.parse(old.decode("utf-8"))
            mutation = change.apply(doc, config)
            data = doc.as_string().encode("utf-8")
        except TOMLKitError as exc:
            raise ConfigError("cannot edit TOML") from exc
        with _staged(path, data) as candidate:
            validate_runtime_namespaces(load_config(candidate))
            if _original(path) != old:
                raise StaleRevision
            if data == old:
                return CommitResult(Snapshot(config, expected), mutation)
            if os.path.lexists(backup):
                _private(backup.lstat())
            with _staged(path, old) as previous:
                os.replace(previous, backup)
            _sync_directory(path.parent)
            if _original(path) != old:
                raise StaleRevision
            os.replace(candidate, path)
            _sync_directory(path.parent)
        snapshot = read(path)
        if snapshot.revision != sha256(data).hexdigest():
            raise OSError("configuration changed after replacement")
        return CommitResult(snapshot, mutation)
