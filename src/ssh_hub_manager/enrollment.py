"""SH18 trust checks. Probing never authenticates or publishes a target."""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
import json
import secrets
from threading import Lock
from time import monotonic

import asyncssh

from .key_store import HostPin, KeyStore, host_token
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
               if (target.host, target.port) == (host, port)]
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


def verify(config: HubConfig, target: Target, store: KeyStore) -> bool:
    """Verify the exact saved local identity without changing policy or TOML."""
    if config.targets.get(target.name) != target or not target.enabled:
        return False
    if config.credential_providers[target.credential_provider].kind != "hub_local":
        return False
    path = target.identity_file
    if path is None:
        return False
    if path.is_relative_to(store.root / "identities"):
        store.verify_saved(target)
    else:
        store.check_external(path)
    return preflight_target(target, config).status == "connected"


def run_cli(config: HubConfig, args) -> int:
    store = KeyStore()
    try:
        if args.operation == "keys":
            print(json.dumps([asdict(view) for view in store.list_keys()]))
            return 0
        target = config.targets[args.name]
        if args.operation == "probe":
            result = asyncio.run(Probes().probe(config, target.host, target.port, actor="cli"))
            print(json.dumps(asdict(result)))
            return 3 if result.trust == "mismatch" else 0
        verified = verify(config, target, store)
        print(json.dumps(dict(job_id=None, state="succeeded" if verified else "failed",
                              stage="verify", target=target.name, key_id=None, key_fingerprint=None,
                              installation="not_attempted", verified=verified, saved=False,
                              enabled=target.enabled, gateway=None, revision=None,
                              error=None if verified else "verify_failed")))
        return 0 if verified else 4
    except TimeoutError:
        error, code = "timeout", 6
    except KeyError:
        error, code = "unknown_target", 2
    except TrustError:
        error, code = "trust_mismatch", 3
    except ValueError:
        error, code = "key_invalid", 3
    except (OSError, asyncssh.Error):
        error, code = ("unreachable", 4) if args.operation == "probe" else ("key_invalid", 3)
    print(json.dumps({"error": error}))
    return code
