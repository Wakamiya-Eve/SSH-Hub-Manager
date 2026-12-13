"""Private, runtime-owned storage for SH18. No network or TOML writes here."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

import asyncssh

from .config import _validate_host
from .models import Target


class KeyStoreError(ValueError):
    """A local credential or binding is unavailable or unsafe."""


@dataclass(frozen=True)
class KeyView:
    key_id: str
    algorithm: str
    fingerprint: str


@dataclass(frozen=True)
class Identity:
    key: KeyView
    identity_file: Path
    known_hosts_file: Path


@dataclass(frozen=True)
class HostPin:
    host: str
    port: int
    public_key: asyncssh.SSHKey

    @property
    def fingerprint(self):
        return self.public_key.get_fingerprint("sha256")

    def record(self):
        token = host_token(self.host, self.port)
        return token.encode("ascii") + b" " + _public(self.public_key)


def host_token(host: str, port: int) -> str:
    _validate_host(host, "enrollment", True)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid SSH port")
    return host if port == 22 else f"[{host}]:{port}"


def _public(key):
    # Drop comments, which may contain local usernames and paths.
    return b" ".join(key.export_public_key("openssh").split()[:2]) + b"\n"


def _bootstrap_id(key):
    return "b-" + hashlib.sha256(key.public_data).hexdigest()


def _view(key_id, key):
    return KeyView(key_id, key.get_algorithm(), key.get_fingerprint("sha256"))


@contextmanager
def _directory(path: Path, *, create=False):
    try:
        resolved = path.resolve()
    except (RuntimeError, OSError):
        raise KeyStoreError("invalid storage path") from None
    if not path.is_absolute() or resolved != path:
        raise KeyStoreError("invalid storage path")
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise KeyStoreError("unsafe storage directory")
        yield fd
    finally:
        os.close(fd)


def _read(directory: int, name: str, *, modes=(0o600,)) -> bytes:
    # All names are generated locally or obtained directly from listdir(fd).
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in modes):
            raise KeyStoreError("unsafe credential file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(65537)
        if not data or len(data) > 65536:
            raise KeyStoreError("invalid credential size")
        return data
    finally:
        os.close(fd)


def _private(data):
    try:
        key = asyncssh.import_private_key(data)
    except (ValueError, asyncssh.Error):
        raise KeyStoreError("unusable private key") from None
    if key.get_algorithm().startswith(("sk-", "ssh-dss")):
        raise KeyStoreError("unsupported private key")
    return key


def _create(directory, name, data, rollback):
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                 0o600, dir_fd=directory)
    rollback.callback(os.unlink, name, dir_fd=directory)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(fd, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    os.fsync(directory)


def _binding(target, pin, view):
    if (pin.host, pin.port) != (target.host, target.port):
        raise KeyStoreError("host binding changed")
    return json.dumps(dict(name=target.identity_name or target.name, host=target.host, port=target.port,
                           user=target.user, host_fingerprint=pin.fingerprint,
                           key_id=view.key_id, fingerprint=view.fingerprint),
                      sort_keys=True).encode()


class KeyStore:
    def __init__(self, root: Path | None = None):
        self.root = root or Path.home() / ".ssh" / "ssh-hub-manager"

    def initialize(self):
        """Explicit setup only. Never chmod, replace or adopt existing unsafe paths."""
        with _directory(self.root, create=True):
            for name in ("bootstrap", "identities", "known_hosts", "pending"):
                with _directory(self.root / name, create=True):
                    pass

    def _bootstrap(self):
        # Pin the Gateway key by public identity, even when copied under a new name.
        with _directory(self.root) as root, _directory(self.root / "bootstrap") as directory:
            gateway = _private(_read(root, "hub_host_ed25519", modes=(0o400, 0o600)))
            for name in sorted(os.listdir(directory)):
                if name.startswith(".") or name.endswith(".pub") or name == "hub_host_ed25519":
                    continue
                try:
                    key = _private(_read(directory, name, modes=(0o400, 0o600)))
                except (OSError, KeyStoreError):
                    continue
                if key.public_data != gateway.public_data:
                    yield key

    def list_keys(self) -> tuple[KeyView, ...]:
        if not os.path.lexists(self.root / "bootstrap"):
            return ()
        views = {}
        for key in self._bootstrap():
            view = _view(_bootstrap_id(key), key)
            views[view.key_id] = view
        return tuple(views.values())

    def bootstrap_key(self, key_id: str) -> asyncssh.SSHKey:
        # Reopen and revalidate by public identity. A swapped file cannot
        # substitute a different key between listing and authorization.
        for key in self._bootstrap():
            if key_id == _bootstrap_id(key):
                return key
        raise KeyStoreError("bootstrap identity unavailable")

    def check_external(self, path: Path) -> None:
        """Allow a saved legacy identity, never bootstrap or the Gateway host key."""
        if path.is_relative_to(self.root / "bootstrap") or path == self.root / "hub_host_ed25519":
            raise KeyStoreError("reserved credential")
        if path.is_symlink():
            raise KeyStoreError("invalid identity")
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            key = _private(_read(fd, path.name, modes=(0o400, 0o600)))
        finally:
            os.close(fd)
        if os.path.lexists(self.root / "hub_host_ed25519"):
            with _directory(self.root) as root:
                gateway = _private(_read(root, "hub_host_ed25519", modes=(0o400, 0o600)))
                if key.public_data == gateway.public_data:
                    raise KeyStoreError("reserved credential")

    def create_identity(self, target: Target, pin: HostPin) -> Identity:
        """For the installer after initial authorization. No CLI generation shortcut."""
        if (target.host, target.port) != (pin.host, pin.port):
            raise KeyStoreError("host binding changed")
        record = pin.record()
        self.initialize()
        key = asyncssh.generate_private_key("ssh-ed25519")
        key_id = secrets.token_hex(16)
        view = _view(key_id, key)
        metadata = _binding(target, pin, view)
        with (_directory(self.root / "identities") as ids,
              _directory(self.root / "known_hosts") as hosts,
              ExitStack() as rollback):
            _create(ids, key_id, key.export_private_key("openssh"), rollback)
            _create(ids, key_id + ".pub", _public(key), rollback)
            _create(hosts, key_id, record, rollback)
            _create(ids, key_id + ".json", metadata, rollback)
            identity = self.verify_identity(target, pin, key_id)
            rollback.pop_all()
            return identity

    def verify_identity(self, target: Target, pin: HostPin, key_id: str) -> Identity:
        if not re.fullmatch("[0-9a-f]{32}", key_id):
            raise KeyStoreError("invalid project identity")
        with (_directory(self.root), _directory(self.root / "identities") as ids,
              _directory(self.root / "known_hosts") as hosts):
            key = _private(_read(ids, key_id))
            view = _view(key_id, key)
            if (view.algorithm != "ssh-ed25519" or
                    _read(ids, key_id + ".pub") != _public(key) or
                    _read(hosts, key_id) != pin.record() or
                    _read(ids, key_id + ".json") != _binding(target, pin, view)):
                raise KeyStoreError("project identity mismatch")
            return Identity(view, self.root / "identities" / key_id,
                            self.root / "known_hosts" / key_id)

    def public_key(self, identity: Identity) -> bytes:
        key_id = identity.key.key_id
        if not re.fullmatch("[0-9a-f]{32}", key_id):
            raise KeyStoreError("invalid project identity")
        with _directory(self.root / "identities") as ids:
            key = _private(_read(ids, key_id))
            if _view(key_id, key) != identity.key:
                raise KeyStoreError("identity changed")
            return _public(key)

    def verify_saved(self, target: Target) -> Identity:
        """Reject cross-target reuse or tampered managed files before preflight."""
        path = target.identity_file
        if (path is None or path.parent != self.root / "identities" or
                not re.fullmatch("[0-9a-f]{32}", path.name) or
                target.known_hosts_file != self.root / "known_hosts" / path.name):
            raise KeyStoreError("invalid project references")
        with _directory(self.root / "known_hosts") as hosts:
            record = _read(hosts, path.name)
        public = asyncssh.import_public_key(record.partition(b" ")[2])
        return self.verify_identity(target, HostPin(target.host, target.port, public), path.name)
