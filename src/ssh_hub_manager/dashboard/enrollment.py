"""HTTPS adapter for single-operator SH18 jobs. Never keep requests in the job registry."""

import asyncio
from dataclasses import asdict, dataclass, replace
import ipaddress
import secrets
from threading import Lock, Thread
from time import monotonic
from typing import Annotated, Literal

import asyncssh
from fastapi import Body, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..config import _PLACEHOLDERS, _USER_NAME
from ..config_store import Conflict
from ..enrollment import (
    Bootstrap, EnrollmentSpec, Probes, Progress, Result, TrustError, enroll, identity_check,
)
from ..enrollment_config import with_target
from ..enrollment_pending import pending_records
from ..key_store import KeyStore
from ..models import Target


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class Endpoint(Strict):
    host: str = Field(min_length=1, max_length=253)
    port: int = Field(ge=1, le=65535)


class Confirmation(Endpoint):
    probe_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{32}$")
    expected_fingerprint: str = Field(pattern=r"^SHA256:[a-zA-Z0-9+/]{43}$")


class Password(Strict):
    type: Literal["password"]
    password: SecretStr = Field(min_length=1, max_length=4096)

    def model_post_init(self, context):
        value = self.password.get_secret_value()
        if ("-----BEGIN " in value and "PRIVATE KEY-----" in value) or "PuTTY-User-Key-File-" in value:
            raise ValueError("private key uploads are not accepted")


class LocalKey(Strict):
    type: Literal["local_key"]
    key_id: str = Field(pattern=r"^b-[a-f0-9]{64}$")


class Verify(Strict):
    mode: Literal["verify"]
    name: str = Field(min_length=1, max_length=64)


class Destination(Confirmation):
    target_kind: Literal["new", "existing"]
    name: str = Field(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
    user: str = Field(min_length=1, max_length=128)
    connect_timeout: int = Field(default=8, ge=1, le=120)


class Resume(Destination):
    mode: Literal["resume"]


class Initialize(Destination):
    mode: Literal["initialize"]
    bootstrap: Password | LocalKey = Field(discriminator="type")


class Repair(Initialize):
    mode: Literal["repair"]
    target_kind: Literal["existing"]
    confirm_repair: bool

    def model_post_init(self, context):
        if not self.confirm_repair:
            raise ValueError("repair confirmation required")


Submission = Annotated[Verify | Resume | Initialize | Repair, Body(discriminator="mode")]


@dataclass
class Job:
    actor: str
    account: tuple
    status: Result
    expires: float | None = None


def _test(config, target, store):
    # Disabled saved identities can be checked without opening their listeners.
    candidate = replace(target, enabled=True)
    try:
        check = identity_check(with_target(config, candidate), candidate, store)
    except (OSError, ValueError, asyncssh.Error):
        check = "key_missing"
    ok = check == "connected"
    result = Result(target.name, stage="verify", enabled=target.enabled, verified=ok,
                    state="succeeded" if ok else "failed",
                    error={"auth_failed": "auth_failed", "trust_mismatch": "trust_mismatch",
                           "key_missing": "key_invalid", "unreachable": "verify_failed"}.get(check))
    return result, check


class Jobs:
    def __init__(self):
        self.lock = Lock()
        self.records: dict[str, Job] = {}
        self.checks = {}

    def _expire(self):
        now = monotonic()
        self.records = {k: j for k, j in self.records.items() if not j.expires or now < j.expires}
        self.checks = {k: v for k, v in self.checks.items() if now < v[2]}

    def get(self, actor, job_id):
        with self.lock:
            self._expire()
            job = self.records.get(job_id)
            if not job or job.actor != actor:
                raise HTTPException(404, "job_missing")
            return job.status

    def running(self, actor):
        with self.lock:
            return [j.status.target for j in self.records.values() if not j.expires and j.actor == actor]

    def overview(self, actor, name, target):
        with self.lock:
            self._expire()
            active = next((job for job in self.records.values()
                           if not job.expires and job.status.target == name), None)
            previous = self.checks.get(name)
            check = previous[1] if previous and target == previous[0] else None
            job_id = active.status.job_id if active and active.actor == actor else None
            return bool(active), job_id, check

    def start(self, actor, target, work):
        job_id = secrets.token_urlsafe(24)
        account = (target.host.casefold(), target.port, target.user)
        job = Job(actor, account, Result(target.name, job_id=job_id, state="queued"))

        def report(progress: Progress):
            with self.lock:
                job.status = Result(**asdict(progress), job_id=job_id, state="running")

        def run():
            try:
                result, check = work(report)
            except Exception:
                # Never send a library exception, secret or raw SSH output to a log or client.
                result, check = replace(job.status, state="failed", error="store_failed"), None
            with self.lock:
                job.status = replace(result, job_id=job_id)
                job.expires = monotonic() + 600
                if check:
                    self.checks[target.name] = (target, check, job.expires)
                elif result.saved:
                    self.checks.pop(target.name, None)

        with self.lock:
            self._expire()
            running = [j for j in self.records.values() if not j.expires]
            if any(j.status.target == target.name or j.account == account for j in running):
                raise HTTPException(409, "enrollment_busy")
            if len(running) >= 4:
                raise HTTPException(409, "enrollment_busy")
            self.records[job_id] = job
            try:
                Thread(target=run, name="hub-enrollment").start()
            except RuntimeError:
                del self.records[job_id]
                raise HTTPException(503, "worker_unavailable") from None
        return dict(job_id=job_id, state="queued")


def _work(spec, path, revision, pin, store, credential):
    # A one-use reader outlives the HTTP request, never the worker.
    secret = []
    bootstrap = None
    if isinstance(credential, Password):
        secret.append(credential.password.get_secret_value())
        bootstrap = Bootstrap(get_password=secret.pop)
    elif isinstance(credential, LocalKey):
        bootstrap = Bootstrap(key_id=credential.key_id)

    def run(report):
        try:
            result = enroll(spec, config_path=path, expected_revision=revision,
                            bootstrap=bootstrap, report=report, pin=pin, store=store)
            return result, None
        finally:
            secret.clear()
    return run


def _state(jobs, actor, store, config, name, item):
    target = config.targets.get(name)
    active, job_id, check = jobs.overview(actor, name, target)
    fingerprint = None
    state = "uninitialized"
    pending = None
    if item:
        state = "pending"
        fingerprint = item.fingerprint
        pending = dict(host=item.host, port=item.port, user=item.user, target_kind=item.target_kind,
                       connect_timeout=item.connect_timeout, installation=item.installation)
    elif target:
        if config.credential_providers[target.credential_provider].kind != "hub_local":
            state = "external"
        elif target.identity_file and target.identity_file.is_relative_to(store.root / "identities"):
            try:
                fingerprint = store.verify_saved(target).key.fingerprint
                state = "ready"
            except (OSError, ValueError, asyncssh.Error):
                state, check = "auth_failed", "key_missing"
        elif (target.identity_file and target.host.casefold() not in _PLACEHOLDERS
              and target.user.casefold() not in _PLACEHOLDERS):
            state = "external"
        if check in ("key_missing", "auth_failed"):
            state = "auth_failed"
    elif not active or not job_id:
        raise HTTPException(404, "unknown_target")
    managed = bool(target and target.identity_file and
                   target.identity_file.is_relative_to(store.root / "identities"))
    return dict(name=name, managed=managed, state="initializing" if active else state, job_id=job_id,
                key_fingerprint=fingerprint, last_check=check, pending=pending)


def register(app, service, requested_version, networks):
    store = KeyStore()
    jobs = Jobs()
    probes = Probes()
    root = "/api/v1/enrollment"
    tasks = "/api/v1/enrollments"

    def approved(config, endpoint):
        # Explicit outbound policy. Never resolve browser-supplied DNS names.
        try:
            ip = ipaddress.IPv4Address(endpoint.host)
        except ValueError:
            raise HTTPException(403, "endpoint_denied") from None
        if not any(ip in net and (net.prefixlen >= 31 or ip not in
                                  (net.network_address, net.broadcast_address)) for net in networks):
            raise HTTPException(403, "endpoint_denied")
        candidate = Target("<enrollment>", endpoint.host, "probe", endpoint.port)
        return with_target(config, candidate)

    @app.get(root + "/keys")
    def keys():
        return store.list_keys()

    @app.get(root + "/targets")
    def targets(request: Request, response: Response):
        snapshot = service.snapshot()
        response.headers["ETag"] = f'"{snapshot.revision}"'
        pending = pending_records(store)
        actor = request.client.host
        rows = [_state(jobs, actor, store, snapshot.config, name, pending.get(name))
                for name in dict.fromkeys([*snapshot.config.targets, *pending])]
        for name in jobs.running(actor):
            if name not in snapshot.config.targets and name not in pending:
                active, job_id, _ = jobs.overview(actor, name, None)
                if active and job_id:
                    rows.append(dict(name=name, state="initializing", job_id=job_id))
        return rows

    @app.get(root + "/targets/{name}")
    def target(request: Request, name: str):
        return _state(jobs, request.client.host, store, service.snapshot().config,
                      name, pending_records(store).get(name))

    @app.post(root + "/probes")
    def probe(request: Request, body: Endpoint):
        config = approved(service.snapshot().config, body)
        try:
            return asyncio.run(probes.probe(config, body.host, body.port, actor=request.client.host))
        except TrustError:
            raise HTTPException(409, "trust_mismatch") from None
        except (OSError, asyncssh.Error):
            raise HTTPException(503, "probe_unavailable") from None

    @app.post(root + "/confirmations")
    def confirm(request: Request, body: Confirmation):
        config = approved(service.snapshot().config, body)
        try:
            token = probes.approve(config, actor=request.client.host, **body.model_dump())
        except TrustError:
            raise HTTPException(409, "invalid_probe") from None
        return dict(probe_id=token)

    @app.post(tasks, status_code=202)
    def submit(request: Request, body: Submission):
        snapshot = service.snapshot()
        config = snapshot.config
        actor = request.client.host
        if isinstance(body, Verify):
            target = config.targets[body.name]
            if (config.credential_providers[target.credential_provider].kind != "hub_local" or
                    not _USER_NAME.fullmatch(target.user) or
                    target.host.casefold() in _PLACEHOLDERS or target.user.casefold() in _PLACEHOLDERS):
                raise HTTPException(409, "not_verifiable")

            def test(report):
                report(Progress(target.name, stage="verify"))
                return _test(config, target, store)
            return jobs.start(actor, target, test)

        version = requested_version(request)
        if version != snapshot.revision:
            raise HTTPException(412, "stale_revision")
        allowed = approved(config, body)
        spec = EnrollmentSpec(**body.model_dump(exclude={"bootstrap", "probe_id"}))
        try:
            candidate = spec.candidate(config)
            pin = probes.confirm(allowed, body.probe_id, actor="approved:" + actor,
                                 host=body.host, port=body.port,
                                 expected_fingerprint=body.expected_fingerprint)
        except TrustError:
            raise HTTPException(409, "invalid_probe") from None
        except Conflict:
            raise HTTPException(409, "config_conflict") from None
        work = _work(spec, service.path or config.source_path, version, pin, store,
                     getattr(body, "bootstrap", None))
        return jobs.start(actor, candidate, work)

    @app.get(tasks + "/{job_id}")
    def status(request: Request, job_id: str):
        return jobs.get(request.client.host, job_id)
