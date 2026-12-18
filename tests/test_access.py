"""Session-generation and one-time grant tests using disposable state."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lungatlas.grants import Grants
from lungatlas.role_access import Gate, Policy


def test_revoked_then_reenabled_while_request_is_in_flight():
    policy = Policy()
    doctor, engineer, admin = (Gate(role, policy) for role in ("doctor", "engineer", "admin"))
    doctor_app, engineer_app = FastAPI(), FastAPI()
    doctor.install(doctor_app)
    engineer.install(engineer_app)
    pending, release = Event(), Event()

    @doctor_app.get("/delayed")
    def delayed():
        pending.set()
        assert release.wait(8)
        return {"answer": "synthetic"}

    @doctor_app.get("/sample")
    def sample():
        return {"ready": True}

    admin_session = admin.issue()
    with TestClient(doctor_app) as d, TestClient(engineer_app) as e, ThreadPoolExecutor(1) as pool:
        d.cookies.set(doctor.cookie, doctor.issue())
        e.cookies.set(engineer.cookie, engineer.issue())
        assert d.get("/sample").status_code == 200
        future = pool.submit(d.get, "/delayed")
        try:
            assert pending.wait(5)
            assert admin.valid(admin_session)
            policy.set_enabled("doctor", False)
            with pytest.raises(PermissionError):
                doctor.issue()
            policy.set_enabled("doctor", True)
        finally:
            release.set()
        old = future.result(9)
        assert old.status_code == 403 and not old.content
        assert d.get("/session/check").status_code == 401
        assert e.get("/session/check").status_code == 204
        d.cookies.set(doctor.cookie, doctor.issue())
        assert d.get("/sample").status_code == 200


def test_single_use_pass_archive_binding_and_switching(tmp_path):
    policy = Policy()
    doctor, admin = Gate("doctor", policy), Gate("admin", policy)
    d, a = doctor.issue(), admin.issue()
    grants = Grants(tmp_path / "passes.db", admin, doctor)
    archive = "collection"

    def allowed():
        return {"a", "b"}

    first = grants.change("a", archive, "", "issue", a)
    with pytest.raises(PermissionError):
        grants.redeem(first["code"], "other", d, allowed)
    pid, handle = grants.redeem(first["code"], archive, d, allowed)
    assert pid == "a"
    with pytest.raises(PermissionError):
        grants.redeem(first["code"], archive, d, allowed)
    assert grants.current(d, archive, allowed, handle, first["revision"])
    assert not grants.current(d, archive, set, handle, first["revision"])
    assert not grants.current(doctor.issue(), archive, allowed, handle, first["revision"])

    second = grants.change("b", archive, "", "issue", a)
    _, replacement = grants.redeem(second["code"], archive, d, allowed)
    assert not grants.current(d, archive, allowed, handle, first["revision"])
    assert grants.current(d, archive, allowed, replacement, second["revision"])
    with pytest.raises(ValueError):
        grants.change("b", archive, "", "revoke", a)
    grants.change("b", archive, second["revision"], "revoke", a)
    assert not grants.current(d, archive, allowed, replacement, second["revision"])


def test_concurrent_redemption_has_one_winner(tmp_path):
    policy = Policy()
    doctor, admin = Gate("doctor", policy), Gate("admin", policy)
    grants = Grants(tmp_path / "passes.db", admin, doctor)
    code = grants.change("a", "demo", "", "issue", admin.issue())["code"]

    def try_redeem(token):
        try:
            grants.redeem(code, "demo", token, lambda: {"a"})
        except PermissionError:
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(try_redeem, [doctor.issue(), doctor.issue()])) == 1


def test_expired_grant_and_wrong_role(tmp_path):
    now = [0]
    policy = Policy()
    doctor, admin = Gate("doctor", policy), Gate("admin", policy)
    grants = Grants(tmp_path / "passes.db", admin, doctor, clock=lambda: now[0])
    with pytest.raises(PermissionError):
        grants.change("a", "demo", "", "issue", doctor.issue())
    code = grants.change("a", "demo", "", "issue", admin.issue())["code"]
    now[0] += 1800
    with pytest.raises(PermissionError):
        grants.redeem(code, "demo", doctor.issue(), lambda: {"a"})
