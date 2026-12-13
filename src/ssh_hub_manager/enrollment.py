"""SH18 host trust, one-time enrollment, independent verification and recovery."""

from __future__ import annotations

import asyncio
import getpass
import json
import re
import secrets
import warnings
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Lock
from time import monotonic

import asyncssh

from . import config_store, enrollment_remote
from .backends import BackendError
from .config_store import Conflict, StaleRevision
from .enrollment_config import EnrollmentSpec, Publish, apply_gateway, with_target
from .enrollment_pending import Pending, lease
from .key_store import HostPin, KeyStore, KeyStoreError, host_token
from .models import HubConfig, Target
from .preflight import preflight_target
from .transport import validate_known_hosts_file


class TrustError(ValueError):
    pass


@dataclass(frozen=True)
class Probe:
    probe_id: str
    algorithm: str
    fingerprint: str
    trust: str
    expires_in: int = 300


def _trust(config: HubConfig, target: Target, pin: HostPin) -> str:
    path = target.known_hosts_file or config.known_hosts_file
    token = host_token(target.host, target.port)
    try:
        if path.is_symlink():
            raise TrustError("unsafe known_hosts")
        data = validate_known_hosts_file(path).read_text(encoding="utf-8")
        # AsyncSSH silently ignores malformed public keys. Do not downgrade
        # an unreadable trust record into an unknown, enrollable endpoint.
        for line in data.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                asyncssh.import_public_key(line.split(None, 2 if line.startswith("@") else 1)[-1])
        # Match the exact OpenSSH endpoint. Avoid fallback to port 22.
        keys, cas, revoked, *_ = asyncssh.import_known_hosts(data).match(token, "", None)
    except (OSError, ValueError, asyncssh.Error):
        raise TrustError("trust record unavailable") from None
    if pin.public_key in revoked or (cas and not keys):
        return "mismatch"
    if not keys:
        return "unknown"
    return "known" if pin.public_key in keys else "mismatch"


def _approved(config: HubConfig, host: str, port: int) -> list[Target]:
    host_token(host, port)
    matches = [target for target in config.targets.values()
               if (target.host.casefold(), target.port) == (host.casefold(), port)]
    if not matches:
        raise TrustError("endpoint not approved")
    return matches


def _status(config, pin):
    targets = _approved(config, pin.host, pin.port)
    values = {_trust(config, target, pin) for target in targets}
    if "mismatch" in values:
        return "mismatch"
    return "known" if "known" in values else "unknown"


class Probes:
    """Short-lived, single-use host key bindings shared by trusted local callers."""

    def __init__(self):
        self._lock = Lock()
        self._pending: dict[str, tuple[float, str, HostPin]] = {}

    async def probe(self, config: HubConfig, host: str, port: int, *, actor: str) -> Probe:
        targets = _approved(config, host, port)
        timeout = min(target.connect_timeout for target in targets)
        async with asyncio.timeout(timeout):
            key = await asyncssh.get_server_host_key(host, port, config=None)
        if key is None:
            raise TrustError("missing server key")
        pin = HostPin(host, port, key)
        trust = _status(config, pin)
        result = Probe(secrets.token_urlsafe(24), key.get_algorithm(), pin.fingerprint, trust)
        if trust != "mismatch":
            with self._lock:
                now = monotonic()
                self._pending = {k: v for k, v in self._pending.items() if v[0] > now}
                self._pending[result.probe_id] = (now + result.expires_in, actor, pin)
        return result

    def approve(self, config: HubConfig, probe_id: str, *, actor: str, host: str,
                port: int, expected_fingerprint: str) -> str:
        """Exchange a probe for a one-use Dashboard approval, preserving its deadline."""
        with self._lock:
            deadline = self._pending.get(probe_id, (0,))[0]
        pin = self.confirm(config, probe_id, actor=actor, host=host, port=port,
                           expected_fingerprint=expected_fingerprint)
        approved = secrets.token_urlsafe(24)
        with self._lock:
            self._pending[approved] = (deadline, "approved:" + actor, pin)
        return approved

    def confirm(self, config: HubConfig, probe_id: str, *, actor: str, host: str,
                port: int, expected_fingerprint: str) -> HostPin:
        with self._lock:
            pending = self._pending.pop(probe_id, None)
        if pending is None:
            raise TrustError("invalid probe")
        deadline, owner, pin = pending
        if (deadline <= monotonic() or owner != actor or
                (host, port) != (pin.host, pin.port) or pin.fingerprint != expected_fingerprint or
                _status(config, pin) == "mismatch"):
            raise TrustError("unconfirmed host")
        return pin


def identity_check(config: HubConfig, target: Target, store: KeyStore) -> str:
    """Verify the exact saved local identity without changing policy or TOML."""
    if config.targets.get(target.name) != target or not target.enabled:
        return "key_missing"
    if config.credential_providers[target.credential_provider].kind != "hub_local":
        return "key_missing"
    path = target.identity_file
    if path is None:
        return "key_missing"
    if path.is_relative_to(store.root / "identities"):
        store.verify_saved(target)
    else:
        store.check_external(path)
    result = preflight_target(target, config)
    if result.status == "connected":
        return "connected"
    # OpenSSH diagnostics are private. Only surface the small status vocabulary.
    detail = result.detail.casefold() if isinstance(getattr(result, "detail", None), str) else ""
    if "host key verification failed" in detail or "host identification has changed" in detail:
        return "trust_mismatch"
    if "permission denied" in detail:
        return "auth_failed"
    return "unreachable"


def verify(config: HubConfig, target: Target, store: KeyStore) -> bool:
    return identity_check(config, target, store) == "connected"


@dataclass(frozen=True, repr=False)
class Bootstrap:
    get_password: Callable[[], str] | None = None
    key_id: str | None = None

    def __post_init__(self):
        if ((self.get_password is None) == (self.key_id is None) or
                (self.get_password is not None and not callable(self.get_password)) or
                (self.key_id is not None and not re.fullmatch(r"b-[a-f0-9]{64}", self.key_id))):
            raise ValueError("select one bootstrap credential")


@dataclass(frozen=True)
class Progress:
    target: str
    stage: str = "trust"
    key_id: str | None = None
    key_fingerprint: str | None = None
    installation: str = "not_attempted"
    verified: bool = False
    saved: bool = False
    enabled: bool | None = None
    gateway: str | None = None
    revision: str | None = None


@dataclass(frozen=True)
class Result(Progress):
    job_id: str | None = None
    state: str = "succeeded"
    error: str | None = None


async def _confirm(config, target, fingerprint):
    probes = Probes()
    probe = await probes.probe(config, target.host, target.port, actor="cli")
    return probes.confirm(config, probe.probe_id, actor="cli", host=target.host,
                          port=target.port, expected_fingerprint=fingerprint)


async def _install(target, spec, pin, previous, bootstrap, store, journal, advance):
    advance("bootstrap")
    try:
        key = store.bootstrap_key(bootstrap.key_id) if bootstrap.key_id else None
    except OSError:
        raise KeyStoreError("bootstrap unavailable") from None
    client = enrollment_remote.OneShotClient(bootstrap.get_password, key)
    async with asyncio.timeout(target.connect_timeout + 15):
        async with enrollment_remote.connect(target, pin, client) as connection:
            if not client.offered:
                raise TrustError("server did not require authentication")
            advance("key")
            identity = store.create_identity(target, pin)
            public = store.public_key(identity)
            item = Pending.start(target, spec.target_kind, identity, pin, previous)
            journal.write(item)  # Durable before the remote account can change.
            advance("install", key_id=item.key_id, key_fingerprint=item.fingerprint,
                    installation="unknown")
            outcome = await enrollment_remote.install(connection, public)
            journal.write(replace(item, installation=outcome))
            advance("install", installation=outcome)
    return identity


def enroll(spec: EnrollmentSpec, *, config_path: Path, expected_revision: str | None,
           bootstrap: Bootstrap | None, report: Callable[[Progress], None] = lambda _: None,
           pin: HostPin | None = None, store: KeyStore | None = None) -> Result:
    """Synchronous local worker. A trusted caller can pass a consumed Probes.confirm pin."""
    store = store or KeyStore()
    progress = Progress(spec.name)

    def advance(stage, **changes):
        nonlocal progress
        progress = replace(progress, stage=stage, **changes)
        report(progress)

    def failed(error):
        return Result(**vars(progress), state="failed", error=error)

    try:
        snapshot = config_store.read(config_path)
        config = snapshot.config
        if spec.mode == "verify":
            if bootstrap or pin or spec != EnrollmentSpec("verify", spec.name):
                return failed("invalid_input")
            old = config.targets.get(spec.name)
            if old is None:
                return failed("unknown_target")
            advance("verify", enabled=old.enabled)
            if not verify(config, old, store):
                return failed("verify_failed")
            return Result(**vars(replace(progress, verified=True)))
        if (spec.mode == "resume") != (bootstrap is None):
            return failed("invalid_input")
        if expected_revision != snapshot.revision:
            return failed("config_conflict")
        try:
            target = spec.candidate(config)
        except (ValueError, TypeError):
            return failed("invalid_input")
        old = config.targets.get(target.name)
        with lease(store, target) as journal:
            item = journal.find()
            # Recovery after a crash between TOML replacement and journal cleanup.
            published = (item is not None and old is not None and
                         old.identity_file == store.root / "identities" / item.key_id)
            if not published:
                config_store.check_write(config_path, expected_revision)
                spec.check(config)
            if item is None and spec.mode == "resume":
                return failed("config_conflict")
            if item and not item.matches(target, spec.target_kind, spec.expected_fingerprint,
                                         old, published):
                return failed("config_conflict")
            advance("trust")
            # Keep the old target and its local trust file in the comparison.
            approved = replace(config, targets={**config.targets, "<enrollment>": target})
            if pin is None:
                try:
                    pin = asyncio.run(_confirm(approved, target, spec.expected_fingerprint))
                except TimeoutError:
                    return failed("timeout")
                except (OSError, asyncssh.Error):
                    return failed("unreachable")
            if ((pin.host, pin.port, pin.fingerprint) !=
                    (target.host, target.port, spec.expected_fingerprint) or
                    _status(approved, pin) == "mismatch"):
                return failed("trust_mismatch")
            if item:
                advance("key", key_id=item.key_id, key_fingerprint=item.fingerprint,
                        installation=item.installation)
                identity = store.verify_identity(target, pin, item.key_id)
                if identity.key.fingerprint != item.fingerprint or item.host_fingerprint != pin.fingerprint:
                    return failed("key_invalid")
            else:
                identity = asyncio.run(_install(target, spec, pin, old, bootstrap, store,
                                                journal, advance))
            bootstrap = None
            candidate = replace(target, identity_file=identity.identity_file,
                                known_hosts_file=identity.known_hosts_file)
            advance("verify")
            if not verify(with_target(config, candidate), candidate, store):
                return failed("verify_failed")
            advance("save", verified=True)
            if _status(approved, pin) == "mismatch":
                return failed("trust_mismatch")
            if published:
                if replace(old, enabled=True) != candidate or config_store.read(config_path) != snapshot:
                    return failed("config_conflict")
            else:
                change = Publish(spec, identity, pin, store)
                snapshot = config_store.commit(config_path, expected_revision, change).snapshot
            advance("save", saved=True, enabled=snapshot.config.targets[target.name].enabled,
                    revision=snapshot.revision, gateway=apply_gateway(snapshot))
            journal.clear()
            return Result(**vars(progress))
    except (StaleRevision, Conflict):
        return failed("config_conflict")
    except (TrustError, asyncssh.HostKeyNotVerifiable):
        return failed("trust_mismatch")
    except TimeoutError:
        return failed("timeout")
    except KeyStoreError:
        return failed("key_invalid")
    except (ValueError, OSError, EOFError, asyncssh.Error, BackendError, getpass.GetPassWarning):
        return failed({"trust": "store_failed", "bootstrap": "auth_failed", "key": "store_failed",
                       "install": "install_failed", "verify": "key_invalid",
                       "save": "store_failed"}[progress.stage])


def _password():
    # Never let getpass fall back to an echoed stdin pipe.
    with open("/dev/tty", "rb"), warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        password = getpass.getpass("Temporary SSH password: ")
    if not password:
        raise ValueError("missing password")
    return password


def run_cli(config: HubConfig, args) -> int:
    store = KeyStore()
    try:
        if args.operation == "keys":
            print(json.dumps([asdict(view) for view in store.list_keys()]))
            return 0
        if args.operation == "probe":
            target = config.targets[args.name]
            probe = asyncio.run(Probes().probe(config, target.host, target.port, actor="cli"))
            print(json.dumps(asdict(probe)))
            return 3 if probe.trust == "mismatch" else 0
        spec = EnrollmentSpec(args.mode, args.name, args.target_kind, args.host, args.user,
                              22 if args.port is None else args.port,
                              8 if args.connect_timeout is None else args.connect_timeout,
                              args.expected_fingerprint, args.confirm_repair)
        if args.mode == "verify" and (args.port is not None or args.connect_timeout is not None):
            raise ValueError("unexpected verify options")
        bootstrap = None
        if args.password or args.key_id is not None:
            bootstrap = Bootstrap(_password if args.password else None, args.key_id)
        revision = config_store.read(args.config).revision if args.mode != "verify" else None
        result = enroll(spec, config_path=args.config, expected_revision=revision,
                        bootstrap=bootstrap, store=store)
        print(json.dumps(asdict(result)))
        if result.error is None:
            return 0
        if result.error == "timeout" or result.installation == "unknown":
            return 6
        return {"invalid_input": 2, "unknown_target": 2, "trust_mismatch": 3, "key_invalid": 3,
                "config_conflict": 5, "store_failed": 5}.get(result.error, 4)
    except TimeoutError:
        error, code = "timeout", 6
    except KeyError:
        error, code = "unknown_target", 2
    except TrustError:
        error, code = "trust_mismatch", 3
    except KeyStoreError:
        error, code = "key_invalid", 3
    except (ValueError, Conflict):
        error, code = "invalid_input", 2
    except (OSError, asyncssh.Error):
        error, code = ("unreachable", 4) if args.operation == "probe" else ("key_invalid", 3)
    print(json.dumps({"error": error}))
    return code
