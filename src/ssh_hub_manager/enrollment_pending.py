"""Local enrollment leases and durable recovery records. Never store bootstrap data."""

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
import fcntl
from hashlib import sha256
import json
import os
import re
import stat
import secrets

from .config_store import Conflict
from .key_store import KeyStore, KeyStoreError, _create, _directory, _read
from .models import Target


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _account(target):
    return target.host.casefold(), target.port, target.user


@dataclass(frozen=True)
class Pending:
    name: str
    host: str
    port: int
    user: str
    target_kind: str
    key_id: str
    fingerprint: str
    host_fingerprint: str
    installation: str
    previous: str
    connect_timeout: int = 8

    def __post_init__(self):
        if (not re.fullmatch("[0-9a-f]{32}", self.key_id) or
                not re.fullmatch("[0-9a-f]{64}", self.previous) or
                not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", self.fingerprint) or
                not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", self.host_fingerprint) or
                self.installation not in ("added", "unchanged", "unknown") or
                type(self.connect_timeout) is not int or not 1 <= self.connect_timeout <= 120 or
                self.target_kind not in ("new", "existing")):
            raise KeyStoreError("invalid pending record")

    @classmethod
    def start(cls, target, kind, identity, pin, previous):
        return cls(target.name, target.host, target.port, target.user, kind,
                   identity.key.key_id, identity.key.fingerprint, pin.fingerprint,
                   "unknown", _digest(asdict(previous) if previous else None), target.connect_timeout)

    def matches(self, target, kind, fingerprint, previous, published):
        return (self.name == target.name and self.host == target.host and
                _account(self) == _account(target) and self.target_kind == kind and
                self.host_fingerprint == fingerprint and
                (published or self.previous == _digest(asdict(previous) if previous else None)))


def _records(directory):
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        try:
            raw = _read(directory, name)
        except FileNotFoundError:  # Another account just committed.
            continue
        try:
            item = Pending(**json.loads(raw))
            if name != _digest(item.name) + ".json":
                raise KeyStoreError("invalid pending record")
            yield item
        except (TypeError, AttributeError, ValueError) as exc:
            raise KeyStoreError("invalid pending record") from exc


def pending_records(store: KeyStore) -> dict[str, Pending]:
    """Read-only recovery view, including new targets not yet present in TOML."""
    if not os.path.lexists(store.root / "pending"):
        return {}
    with _directory(store.root), _directory(store.root / "pending") as directory:
        return {item.name: item for item in _records(directory)}


@dataclass(frozen=True)
class Journal:
    directory: int
    target: Target

    @property
    def filename(self):
        return _digest(self.target.name) + ".json"

    def find(self) -> Pending | None:
        found = None
        for item in _records(self.directory):
            if item.name == self.target.name:
                found = item
            elif _account(item) == _account(self.target):
                raise Conflict("account already pending")
        return found

    def write(self, item: Pending):
        tmp = "." + secrets.token_hex(16)
        with ExitStack() as rollback:
            _create(self.directory, tmp, json.dumps(vars(item)).encode(), rollback)
            os.replace(tmp, self.filename, src_dir_fd=self.directory, dst_dir_fd=self.directory)
            rollback.pop_all()
        os.fsync(self.directory)

    def clear(self):
        os.unlink(self.filename, dir_fd=self.directory)
        os.fsync(self.directory)


@contextmanager
def enrollment_locks(store: KeyStore, *keys):
    """Nonblocking leases shared by enrollment and host renaming."""
    with _directory(store.root) as root, ExitStack() as stack:
        for key in keys:
            name = ".enroll-" + _digest(key) + ".lock"
            fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                         0o600, dir_fd=root)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                    info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600):
                raise KeyStoreError("unsafe enrollment lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Conflict("enrollment busy") from exc
        yield


@contextmanager
def lease(store: KeyStore, target: Target):
    store.initialize()
    with (enrollment_locks(store, target.name, _account(target)),
          _directory(store.root / "pending") as directory):
        yield Journal(directory, target)
