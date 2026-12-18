"""Synthetic inputs only. Run in memory without a platform or a file server."""

import asyncio
from pathlib import Path

import pytest
from fastapi import HTTPException

from lungatlas.operations import (
    ASSETS,
    TERMS,
    UPDATE,
    PLANS,
    Operations,
    asset_handler,
    ontology_handler,
    register_operation_tools,
    replay,
    update_handler,
)
from lungatlas.knowledge_updates import check
from lungatlas.server import ChartService, register_chart_tools

SKILLS = Path(__file__).parents[1] / "skills"


def run(kind, handler):
    service = Operations()
    with service.job(kind, lambda: True, handler) as ticket:
        plan, signal = PLANS[kind]
        for name in plan:
            assert service.advance(ticket, signal) == name
            response = service.step(ticket, name)
            assert set(response) == {"signal", "tool", "digest"}
            signal = response["signal"]
        results = service.finish(ticket, service.advance(ticket, signal))
        with pytest.raises(ValueError):
            service.step(ticket, plan[0])
        return results


def update(state):
    rows = "别名,标准名称\n演示肺影A,演示肺影B\n演示肺影A,演示肺影B\n"
    return update_handler([("csv", rows.encode())], lambda: True, lambda: state)


def test_prepare_uses_current_version_and_never_mutates_catalog():
    state = {"version": 1, "items": []}
    answer = run("update", update(state))
    assert answer[UPDATE[3]]["review"] == 1
    assert state == {"version": 1, "items": []}
    handler = update(state)
    for name in UPDATE[:3]:
        handler(name)
    state["version"] += 1
    with pytest.raises(ValueError, match="版本或候选"):
        handler(UPDATE[3])


def test_duplicate_and_cycle_rejected():
    ab = dict(
        subject="A", relation="part_of", target="B", previous=0, kind="graph", live=True, id=1
    )
    bc = {**ab, "subject": "B", "target": "C", "id": 2}
    for row in (ab, {**ab, "subject": "C", "target": "A"}):
        with pytest.raises(HTTPException) as exc:
            check(row, [ab, bc])
        assert exc.value.status_code == 409


def test_graph_boundary():
    graph = dict(
        private=False,
        versions=[],
        nodes=[("a", "note", "one"), ("b", "finding", "one")],
        edges=[("a", "mentions", "b", 1)],
        checks=[],
    )
    assert run("assets", asset_handler(graph))["graph_quality_check"]["errors"] == 0
    graph["nodes"][-1] = ("b", "finding", "other")
    with pytest.raises(ValueError, match="跨档案"):
        run("assets", asset_handler(graph))


def test_proposal_requires_a_matching_preview():
    term = dict(alias="A", target="B", stamp="one")
    cohorts = (["pending", "pending"], ["pending", "candidate"])
    plan = dict(kind="publish", version=3, stamp="one", preview=replay(*cohorts))

    def proposal():
        return ontology_handler(lambda: term, lambda t: cohorts, confirmed=plan)

    assert run("simulate", proposal())["ontology_simulate"]["trial"] == 1
    assert run("publish", proposal())["ontology_publish"]["version"] == 4
    with pytest.raises(ValueError, match="人工确认"):
        run("rollback", proposal())
    term["stamp"] = "changed"
    with pytest.raises(ValueError, match="来源已改变"):
        run("publish", proposal())


def test_revoke_while_processing_and_expiry():
    clock = [0]
    service = Operations(clock=lambda: clock[0])
    auth = [True]

    def revoke(name):
        auth[0] = False
        return {}

    with service.job("assets", lambda: auth[0], revoke) as ticket:
        with pytest.raises(ValueError):
            service.advance(ticket, "other")
        service.advance(ticket, PLANS["assets"][1])
        with pytest.raises(ValueError, match="任务失效"):
            service.step(ticket, ASSETS[0])
    with service.job("update", lambda: True, lambda _: {}) as ticket:
        service.advance(ticket, PLANS["update"][1])
        receipt = service.step(ticket, UPDATE[0])["signal"]
        with pytest.raises(ValueError):
            service.advance(ticket, receipt + "other")
        clock[0] = 226
        with pytest.raises(ValueError, match="任务失效"):
            service.advance(ticket, receipt)


def test_skill_contracts():
    files = list(SKILLS.glob("*/SKILL.md"))
    assert len(files) == 4
    for plan, marker in (
        *PLANS.values(),
        (("la_chart_read", "la_chart_check"), "LA_CHART_SCOPE_V1"),
    ):
        docs = [p.read_text("utf8") for p in files if marker in p.read_text("utf8")]
        assert len(docs) == 1 and all(name in docs[0] for name in plan)


def test_fastmcp_isolates_tool_sets_and_dispatches_in_process():
    from mcp.server.fastmcp import FastMCP

    async def verify():
        service = Operations()
        consult = FastMCP("consult")
        register_chart_tools(consult, ChartService(lambda _: True, lambda *_: {}))
        assert {t.name for t in await consult.list_tools()} == {"la_chart_read", "la_chart_check"}
        for role, names in (("governance", ASSETS + TERMS), ("update", UPDATE)):
            mcp = FastMCP(role)
            register_operation_tools(mcp, service, role=role)
            assert {t.name for t in await mcp.list_tools()} == set(names)
            assert all(
                set(t.inputSchema["properties"]) == {"ticket"} for t in await mcp.list_tools()
            )
        with service.job("update", lambda: True, update({"version": 1, "items": []})) as ticket:
            service.advance(ticket, PLANS["update"][1])
            output = await mcp.call_tool(UPDATE[0], {"ticket": ticket})
            assert "UPD_OK_" in str(output)
            assert "演示肺影" not in str(output)

    asyncio.run(verify())
