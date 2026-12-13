"""Use the actual ASGI API, isolated SSH account and independent OpenSSH connection."""

import ipaddress
import json
from threading import Event
import time
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient

from ssh_hub_manager import config_store, enrollment
from ssh_hub_manager.dashboard import enrollment as adapter
from ssh_hub_manager.dashboard.app import create_app
from ssh_hub_manager.dashboard.service import DashboardService
from test_enrollment_install import lab, run, key


BASE = "https://127.0.0.1:8780"
TOKEN = "a" * 44
AUTH = {"Authorization": "Bearer " + TOKEN}
ROOT = "/api/v1/enrollment"
JOBS = ROOT + "s"
ENDPOINT = dict(host="127.0.0.1", port=22)


def app_for(lab):
    service = DashboardService(config_store.read(lab.path).config, lab.backend, path=lab.path)
    return create_app(service, TOKEN, enrollment_networks=[ipaddress.ip_network("127.0.0.1/32")])


def client(app, base=BASE, peer="127.0.0.1"):
    return TestClient(app, base_url=base, headers={**AUTH, "Origin": base}, client=(peer, 1234))


def etag(http):
    return {"If-Match": http.get(ROOT + "/targets").headers["etag"]}


def approved(http, endpoint, fingerprint):
    probe = http.post(ROOT + "/probes", json=endpoint)
    assert probe.status_code == 200 and probe.json()["fingerprint"] == fingerprint
    body = dict(**endpoint, expected_fingerprint=fingerprint, probe_id=probe.json()["probe_id"])
    grant = http.post(ROOT + "/confirmations", json=body)
    assert grant.status_code == 200
    return {**body, **grant.json()}


def wait(http, response):
    assert response.status_code == 202, response.text
    job = response.json()
    assert job["state"] == "queued"
    for _ in range(250):
        status = http.get(JOBS + "/" + job["job_id"])
        assert status.status_code == 200
        if status.json()["state"] in ("succeeded", "failed"):
            return status.json()
        time.sleep(0.04)
    pytest.fail("enrollment did not terminate")


def test_boundary_precedes_body_parsing_and_probes(lab, monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(asyncssh, "get_server_host_key", call)
    app = app_for(lab)
    with client(app, BASE.replace("https:", "http:")) as http:
        for path in (ROOT + "/keys", ROOT + "/targets/test", JOBS + "/missing"):
            assert http.get(path, headers={"X-Forwarded-Proto": "https"}).status_code == 403
        for path in (ROOT + "/probes", ROOT + "/confirmations", JOBS):
            res = http.post(path, content=b"{", headers={"Content-Type": "application/json"})
            assert res.status_code == 403
            assert res.headers["cache-control"] == "no-store"
    with client(app) as http:
        assert http.post(JOBS, headers={"Origin": "https://elsewhere"}, json={}).status_code == 403
        assert http.get(ROOT + "/keys", headers={"Authorization": "bad"}).status_code == 401
        del http.headers["origin"]
        assert http.post(JOBS, json={}).status_code == 403
    with client(app, peer="203.0.113.1") as http:
        assert http.get(ROOT + "/keys").status_code == 403
    call.assert_not_called()


def test_allowlist_rejects_unapproved_hosts_before_network(lab, monkeypatch):
    call = AsyncMock()
    monkeypatch.setattr(asyncssh, "get_server_host_key", call)
    with client(app_for(lab)) as http:
        for host in ("127.0.0.2", "other.example", "192.168.7.21", "::1", "169.254.169.254"):
            assert http.post(ROOT + "/probes", json=dict(host=host, port=22)).status_code == 403
        assert http.post(ROOT + "/probes", json=dict(**ENDPOINT, command="id")).status_code == 422
        assert http.post(ROOT + "/probes", json=dict(host="127.0.0.1", port=True)).status_code == 422
    call.assert_not_called()


@pytest.mark.parametrize("use_key", [False, True])
def test_https_project_install_and_verify(lab, caplog, use_key):
    def scenario(spec):
        app = app_for(lab)
        with client(app) as http:
            view, = http.get(ROOT + "/keys").json()
            assert set(view) == {"key_id", "algorithm", "fingerprint"}
            auth = (dict(type="local_key", key_id=view["key_id"]) if use_key else
                    dict(type="password", password="disposable-secret"))
            data = approved(http, dict(host=spec.host, port=spec.port), spec.expected_fingerprint)
            body = dict(**data, name="lab", user=spec.user, mode="initialize",
                        target_kind="new", bootstrap=auth)
            headers = etag(http)
            assert http.post(JOBS, json=body).status_code == 428
            assert http.post(JOBS, json=body, headers={"If-Match": '"old"'}).status_code == 412
            job = wait(http, http.post(JOBS, json=body, headers=headers))
            assert job["saved"] and job["verified"] and job["installation"] == "added", job
            assert job["enabled"] and job["gateway"] == "unconfirmed"
            state = http.get(ROOT + "/targets/lab").json()
            assert state["state"] == "ready" and state["key_fingerprint"] == job["key_fingerprint"]
            assert http.post(JOBS, json=body, headers=etag(http)).status_code == 409
            lab.temp_path.unlink()
            result = wait(http, http.post(JOBS, json=dict(name="lab", mode="verify")))
            assert result["verified"] and not result["saved"]
            assert http.get(ROOT + "/targets/lab").json()["last_check"] == "connected"
            assert lab.installs == 1 and lab.passwords == int(not use_key) and lab.verified == 2
            for text in ("disposable-secret", view["key_id"], str(lab.home), "PRIVATE KEY"):
                assert text not in json.dumps([job, state, result]) + caplog.text + lab.path.read_text()
            assert http.get(JOBS + "/" + job["job_id"]).headers["cache-control"] == "no-store"
            with client(app, peer="127.0.0.2") as other:
                assert other.get(JOBS + "/" + job["job_id"]).status_code == 404

    run(lab, scenario)


def test_pending_new_target_survives_restart(lab):
    lab.after_install = lambda: lab.path.write_bytes(lab.path.read_bytes() + b"# changed\n")

    def scenario(spec):
        endpoint = dict(host=spec.host, port=spec.port)
        with client(app_for(lab)) as http:
            data = approved(http, endpoint, spec.expected_fingerprint)
            body = dict(**data, name="lab", user="owner", mode="initialize", connect_timeout=5,
                        target_kind="new", bootstrap=dict(type="password", password="disposable-secret"))
            failed = wait(http, http.post(JOBS, json=body, headers=etag(http)))
            assert failed["error"] == "config_conflict" and failed["verified"] and not failed["saved"]
        with client(app_for(lab)) as http:
            assert http.get(JOBS + "/" + failed["job_id"]).status_code == 404
            item = next(t for t in http.get(ROOT + "/targets").json() if t["name"] == "lab")
            assert item["state"] == "pending" and item["pending"]["connect_timeout"] == 5
            busy = http.patch("/api/v1/configurations/targets/test", headers=etag(http),
                              json={"rename_to": "lab"})
            assert busy.status_code == 409 and busy.json()["detail"] == "pending_identity"
            assert "bootstrap" not in str(item) and "disposable-secret" not in str(item)
            data = approved(http, endpoint, spec.expected_fingerprint)
            resume = dict(**data, name="lab", user="owner", mode="resume", target_kind="new", connect_timeout=5)
            result = wait(http, http.post(JOBS, json=resume, headers=etag(http)))
            assert result["saved"] and result["key_id"] == failed["key_id"]
            assert lab.installs == lab.passwords == 1
            assert http.get(ROOT + "/targets/lab").json()["pending"] is None

    run(lab, scenario)


def test_strict_request_shape_and_unconfirmed_probes(lab, monkeypatch, caplog):
    host = key()
    monkeypatch.setattr(asyncssh, "get_server_host_key", AsyncMock(return_value=host.convert_to_public()))
    with client(app_for(lab)) as http:
        raw = http.post(ROOT + "/probes", json=ENDPOINT).json()
        data = dict(**ENDPOINT, probe_id=raw["probe_id"], expected_fingerprint=raw["fingerprint"])
        auth = dict(type="password", password="do-not-echo")
        body = dict(**data, mode="initialize", target_kind="new", name="lab", user="owner", bootstrap=auth)
        for invalid in (dict(mode="verify"), dict(mode="repair"), dict(mode="resume"),
                        dict(confirm_repair=True), dict(identity_file="/not-allowed"),
                        dict(bootstrap=dict(**auth, key_id="b-" + "a" * 64)),
                        dict(bootstrap=dict(type="local_key", key_id="../../test")),
                        dict(bootstrap=dict(type="password", password="-----BEGIN OPENSSH PRIVATE KEY-----")),
                        dict(bootstrap=dict(type="password", password="")), dict(port="22")):
            response = http.post(JOBS, json={**body, **invalid}, headers=etag(http))
            assert response.status_code == 422
            assert "do-not-echo" not in response.text + caplog.text
        assert http.post(JOBS, json=body, headers=etag(http)).status_code == 409
        probe = http.post(ROOT + "/probes", json=ENDPOINT).json()
        wrong = {**data, "probe_id": probe["probe_id"], "expected_fingerprint": key().get_fingerprint()}
        assert http.post(ROOT + "/confirmations", json=wrong).status_code == 409
        assert not lab.installs


def test_duplicate_busy_expiry_and_safe_error(lab, monkeypatch, caplog):
    now = 100.
    monkeypatch.setattr(adapter, "monotonic", lambda: now)
    entered, release = Event(), Event()

    def check(*args):
        entered.set()
        release.wait(5)
        raise RuntimeError("private-error-must-not-leak")

    monkeypatch.setattr(adapter, "identity_check", check)
    with client(app_for(lab)) as http:
        body = dict(mode="verify", name="test")
        response = http.post(JOBS, json=body)
        try:
            assert entered.wait(2)
            assert http.post(JOBS, json=body).status_code == 409
            state = http.get(ROOT + "/targets/test").json()
            assert state["state"] == "initializing" and state["job_id"] == response.json()["job_id"]
        finally:
            release.set()
        failed = wait(http, response)
        assert failed["error"] == "store_failed"
        assert "private-error" not in caplog.text + str(failed)
        now += 601
        assert http.get(JOBS + "/" + failed["job_id"]).status_code == 404


def test_expired_approval_keeps_original_deadline_and_peer(lab, monkeypatch):
    host = key()
    now = 0
    monkeypatch.setattr(enrollment, "monotonic", lambda: now)
    monkeypatch.setattr(asyncssh, "get_server_host_key", AsyncMock(return_value=host.convert_to_public()))
    app = app_for(lab)
    with client(app) as http, client(app, peer="127.0.0.2") as other:
        probe = http.post(ROOT + "/probes", json=ENDPOINT).json()
        data = dict(**ENDPOINT, probe_id=probe["probe_id"], expected_fingerprint=probe["fingerprint"])
        assert other.post(ROOT + "/confirmations", json=data).status_code == 409
        probe = http.post(ROOT + "/probes", json=ENDPOINT).json()
        now = 295
        reply = http.post(ROOT + "/confirmations", json={**data, "probe_id": probe["probe_id"]})
        assert reply.status_code == 200
        now = 301
        body = dict(**ENDPOINT, **reply.json(), expected_fingerprint=probe["fingerprint"],
                    name="lab", user="owner", mode="resume", target_kind="new")
        assert http.post(JOBS, json=body, headers=etag(http)).status_code == 409


@pytest.mark.parametrize("repair", [False, True])
def test_fill_or_repair_in_place_and_check_while_disabled(lab, repair, monkeypatch):
    data = lab.path.read_text().replace("enabled = true", "enabled = false")
    lab.path.write_text(data if repair else data.replace("192.0.2.10", "CHANGE_ME"))
    before = config_store.read(lab.path).config

    def scenario(spec):
        with client(app_for(lab)) as http:
            first = http.get(ROOT + "/targets/test").json()
            assert first["state"] == ("external" if repair else "uninitialized")
            approval = approved(http, dict(host=spec.host, port=spec.port), spec.expected_fingerprint)
            body = dict(**approval, name="test", user="owner", target_kind="existing",
                        mode="repair" if repair else "initialize",
                        bootstrap=dict(type="password", password="disposable-secret"))
            if repair:
                assert http.post(JOBS, json=body, headers=etag(http)).status_code == 422
                body["confirm_repair"] = True
            job = wait(http, http.post(JOBS, json=body, headers=etag(http)))
            assert job["saved"] and not job["enabled"], job
            saved = config_store.read(lab.path)
            assert saved.config.sessions == before.sessions and not saved.config.targets["test"].enabled
            assert http.get(ROOT + "/targets/test").json()["managed"]
            assert http.patch("/api/v1/configurations/targets/test", headers=etag(http),
                              json={"host": "other.example"}).status_code == 409
            verify = dict(mode="verify", name="test")
            assert wait(http, http.post(JOBS, json=verify))["verified"]
            assert config_store.read(lab.path) == saved
            for check, state in (("unreachable", "ready"), ("trust_mismatch", "ready"),
                                 ("auth_failed", "auth_failed"), ("key_missing", "auth_failed")):
                monkeypatch.setattr(adapter, "identity_check", Mock(return_value=check))
                assert not wait(http, http.post(JOBS, json=verify))["verified"]
                result = http.get(ROOT + "/targets/test").json()
                assert result["state"] == state and result["last_check"] == check
            assert lab.installs == 1 and config_store.read(lab.path) == saved

    run(lab, scenario)


def test_timeout_releases_unread_password_and_does_not_retry(lab, monkeypatch):
    readers = []
    host = key()
    monkeypatch.setattr(asyncssh, "get_server_host_key", AsyncMock(return_value=host.convert_to_public()))

    def timeout(spec, *, bootstrap, **kwargs):
        readers.append(bootstrap.get_password)
        return enrollment.Result(spec.name, stage="bootstrap", state="failed", error="timeout")

    monkeypatch.setattr(adapter, "enroll", timeout)
    with client(app_for(lab)) as http:
        data = approved(http, ENDPOINT, host.get_fingerprint())
        body = dict(**data, name="lab", user="owner", mode="initialize", target_kind="new",
                    bootstrap=dict(type="password", password="disposable-secret"))
        job = wait(http, http.post(JOBS, json=body, headers=etag(http)))
        assert job["error"] == "timeout" and "disposable-secret" not in str(job)
        reader, = readers
        with pytest.raises(IndexError):
            reader()


def test_probe_timeout_no_private_diagnostics(lab, monkeypatch):
    call = AsyncMock(side_effect=TimeoutError("sensitive host diagnostics"))
    monkeypatch.setattr(asyncssh, "get_server_host_key", call)
    with client(app_for(lab)) as http:
        response = http.post(ROOT + "/probes", json=ENDPOINT)
        assert response.status_code == 503 and response.json() == {"detail": "probe_unavailable"}
        call.assert_awaited_once()
        assert not lab.installs


def test_managed_alias_rename_keeps_login_and_repair_rebinds(lab):
    def scenario(spec):
        endpoint = dict(host=spec.host, port=spec.port)
        with client(app_for(lab)) as http:
            data = approved(http, endpoint, spec.expected_fingerprint)
            auth = dict(type="password", password="disposable-secret")
            body = dict(**data, name="lab", user="owner", mode="initialize", target_kind="new", bootstrap=auth)
            first = wait(http, http.post(JOBS, json=body, headers=etag(http)))
            assert first["saved"]
            files = {f: f.read_bytes() for f in (lab.store.root / "identities").iterdir()}
            root = "/api/v1/configurations/targets/"
            old = "lab"
            for new in ("lab-a", "lab-b", "lab", "final"):
                response = http.patch(root + old, headers=etag(http), json={"rename_to": new})
                assert response.status_code == 200, response.text
                target = config_store.read(lab.path).config.targets[new]
                assert lab.store.verify_saved(target).key.key_id == first["key_id"]
                assert target.identity_name == (None if new == "lab" else "lab")
                assert http.get(ROOT + "/targets/" + new).json()["state"] == "ready"
                old = new
            assert wait(http, http.post(JOBS, json=dict(mode="verify", name=old)))["verified"]
            assert lab.installs == lab.passwords == 1
            assert {f: f.read_bytes() for f in files} == files
            assert http.patch(root + old, headers=etag(http), json={"enabled": False}).status_code == 200
            data = approved(http, endpoint, spec.expected_fingerprint)
            repair = dict(**data, name=old, user="owner", mode="repair", target_kind="existing",
                          confirm_repair=True, bootstrap=auth)
            job = wait(http, http.post(JOBS, json=repair, headers=etag(http)))
            assert job["saved"] and job["key_id"] != first["key_id"]
            target = config_store.read(lab.path).config.targets[old]
            assert target.identity_name is None and lab.store.verify_saved(target).key.key_id == job["key_id"]

    run(lab, scenario)


def test_rename_respects_busy_source_and_destination_aliases(lab):
    from ssh_hub_manager.enrollment_pending import enrollment_locks

    before = lab.path.read_bytes()
    with client(app_for(lab)) as http:
        for alias in ("test", "new"):
            with enrollment_locks(lab.store, alias):
                result = http.patch("/api/v1/configurations/targets/test", headers=etag(http),
                                    json={"rename_to": "new"})
                assert result.status_code == 409
    assert lab.path.read_bytes() == before
