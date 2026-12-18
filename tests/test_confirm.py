"""Exercise the actual HTTP handlers with an in-memory host and synthetic labels."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from lungatlas import answers
from lungatlas.role_access import Gate, Policy

QUESTION = "那次体征如何？"


def start(tmp_path):
    import lungatlas.followups as flow

    policy = Policy()
    gate = Gate("doctor", policy)
    one, two = gate.issue(), gate.issue()
    clock = [0]
    db = tmp_path / "totals.sqlite3"
    rows = [
        dict(
            key=name,
            visit=visit,
            day="2001-04-17",
            kind=kind,
            title="private-title",
            body="private-body-" + name,
        )
        for name, visit, kind in [
            ("anchor", "A", "ct"),
            ("first", "A", "vital"),
            ("not-allowed", "A", "vital"),
            ("second", "A", "vital"),
            ("wrong-visit", "B", "vital"),
        ]
    ]
    view = flow.ChartView(
        {"patient_id": "fixture-only", "records": rows},
        frozenset({"anchor", "first", "second", "wrong-visit"}),
        "anchor",
        {"pid": "fixture-only", "revision": "rev-one"},
    )
    state = {"view": view}
    counters = flow.Decisions(db)
    service = flow.Followups(gate, lambda token: state["view"], counters, clock=lambda: clock[0])
    return service, state, gate, one, two, clock, db, counters


def test_followup_entry_requires_explicit_document_authorization():
    plan = getattr(answers, "visit_plan", None)
    assert plan is not None
    p = {
        "records": [
            {"key": "ct", "visit": "A", "day": "2001-01-12", "kind": "ct"},
            {"key": "v", "visit": "A", "day": "2001-01-12", "kind": "vital"},
        ]
    }
    assert plan(p, QUESTION, set(), "ct") == ("blocked", ())


def test_http_only_exposes_choices_until_confirmation(tmp_path):
    import lungatlas.followups as flow

    svc, state, gate, one, two, _, db, counters = start(tmp_path)
    app = FastAPI()
    gate.install(app)
    flow.install_followups(app, svc)
    with TestClient(app) as client:
        assert client.post("/followups", json={"question": QUESTION}).status_code == 401
        client.cookies.set(gate.cookie, one)
        assert (
            client.post("/followups", json={"question": QUESTION, "scope": []}).status_code == 400
        )
        pending = client.post("/followups", json={"question": QUESTION})
        data = pending.json()
        assert pending.status_code == 200 and data["status"] == "clarify"
        assert "private-" not in pending.text and "not-allowed" not in pending.text
        assert "first" not in pending.text and "second" not in pending.text
        assert [x["position"] for x in data["choices"]] == [2, 3]
        req = {"ticket": data["ticket"], "number": 2}
        client.cookies.set(gate.cookie, two)
        assert client.post("/followups/confirm", json=req).status_code == 409
        client.cookies.set(gate.cookie, one)
        picked = client.post("/followups/confirm", json=req)
        assert picked.json()["answer"].endswith("private-body-second")
        assert "private-body-first" not in picked.text and "not-allowed" not in picked.text
        assert "no-store" in picked.headers["cache-control"]
        repeat = client.post("/followups/confirm", json=req)
        assert repeat.status_code == 409 and not repeat.content
    assert counters.totals() == {"clarify": 1, "confirmed": 1, "invalidated": 2}
    with sqlite3.connect(db) as conn:
        assert [c[1] for c in conn.execute("pragma table_info(decisions)")] == ["event", "count"]
        dump = "\n".join(conn.iterdump())
        for secret in (QUESTION, one, two, data["ticket"], "private-", "fixture-only", "rev-one"):
            assert secret not in dump
        with pytest.raises(ValueError):
            counters.add("private-body")


@pytest.mark.parametrize(
    "change",
    [
        "scope",
        "previous",
        "body",
        "reorder",
        "revision",
        "switch",
        "revoke",
        "expired",
        "rotated",
        "new-question",
        "empty",
    ],
)
def test_never_release_from_stale_choices(tmp_path, change):
    svc, state, gate, one, _, clock, _, _ = start(tmp_path)
    ticket = svc.ask(one, QUESTION)["ticket"]
    view = state["view"]
    if change == "scope":
        state["view"] = replace(view, allowed=view.allowed - {"second"})
    elif change == "previous":
        state["view"] = replace(view, previous="second")
    elif change == "body":
        view.chart["records"][1]["body"] = "changed"
    elif change == "reorder":
        view.chart["records"].reverse()
    elif change == "revision":
        view.grant["revision"] = "next"
    elif change == "switch":
        view.chart["patient_id"] = "different"
    elif change == "revoke":
        state["view"] = None
    elif change == "expired":
        clock[0] = 90
    elif change == "rotated":
        gate.policy.set_enabled("doctor", False)
        gate.policy.set_enabled("doctor", True)
    elif change == "empty":
        state["view"] = replace(view, allowed=frozenset())
    else:
        svc.ask(one, "那次门诊记录")
    with pytest.raises(PermissionError):
        svc.confirm(one, ticket, 1)


def test_single_use_confirm_even_if_two_tabs_submit(tmp_path):
    svc, _, _, one, _, _, _, _ = start(tmp_path)
    ticket = svc.ask(one, QUESTION)["ticket"]

    def pick(index):
        try:
            return svc.confirm(one, ticket, index)["status"]
        except PermissionError:
            return "blocked"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(pick, (1, 2))) == ["blocked", "confirmed"]


@pytest.mark.parametrize("pick", [False, 0, -1, "1", 3])
def test_no_negative_indexing_or_type_coercion(tmp_path, pick):
    svc, _, _, one, _, _, _, _ = start(tmp_path)
    ticket = svc.ask(one, QUESTION)["ticket"]
    with pytest.raises(PermissionError):
        svc.confirm(one, ticket, pick)


def test_unique_answer_and_blocked_scope_use_only_authorized_docs(tmp_path):
    svc, state, _, one, _, _, _, counters = start(tmp_path)
    state["view"] = replace(state["view"], allowed=frozenset(["anchor", "second"]))
    assert svc.ask(one, QUESTION)["answer"].endswith("private-body-second")
    state["view"] = replace(state["view"], allowed=frozenset())
    assert svc.ask(one, QUESTION) == {"status": "blocked"}
    assert counters.totals() == {"blocked": 1, "direct": 1}


def test_choice_displays_valid_time_only(tmp_path):
    svc, state, _, one, _, _, _, _ = start(tmp_path)
    state["view"].chart["records"][1]["time"] = "03:45"
    state["view"].chart["records"][3]["time"] = "private-title"
    choices = svc.ask(one, QUESTION)["choices"]
    assert [c.get("time") for c in choices] == ["03:45", ""]


def test_expiry_during_last_permission_read_is_rejected(tmp_path):
    svc, _, _, one, _, clock, _, _ = start(tmp_path)
    ticket = svc.ask(one, QUESTION)["ticket"]
    original = svc.open_chart

    def delayed(token):
        clock[0] += 46
        return original(token)

    svc.open_chart = delayed
    with pytest.raises(PermissionError):
        svc.confirm(one, ticket, 1)


def test_change_received_during_direct_answer_blocks_body(tmp_path):
    svc, state, _, one, _, _, _, _ = start(tmp_path)
    state["view"] = replace(state["view"], allowed=frozenset(["anchor", "second"]))
    views = iter([state["view"], None])
    svc.open_chart = lambda token: next(views)
    with pytest.raises(PermissionError):
        svc.ask(one, QUESTION)


def test_date_filter_in_minimal_host_view_does_not_require_unrelated_metadata(tmp_path):
    svc, state, _, one, _, _, _, _ = start(tmp_path)
    state["view"] = replace(state["view"], allowed=frozenset(["anchor", "second"]))
    assert svc.ask(one, "那次2001年4月17日的体征")["status"] == "direct"
    assert svc.ask(one, "那次2001年5月17日的体征")["status"] == "blocked"
    assert svc.ask(one, "那次2001年2月30日的体征")["status"] == "blocked"


def test_concurrent_counters_do_not_lose_updates(tmp_path):
    _, _, _, _, _, _, _, counters = start(tmp_path)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(counters.add, ["clarify"] * 8))
    assert counters.totals() == {"clarify": 8}
