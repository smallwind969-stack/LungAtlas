"""No servers, network calls, stored records or user identities."""
import asyncio
import json
import uuid

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lungatlas.answers import check, facts, ollama_selector
from lungatlas.bridge import checked_stream, install_router, run_nexent
from lungatlas.demo import events, run_demo, simulate_agent
from lungatlas.server import ChartService, TOOLS, register_chart_tools


@pytest.fixture
def chart():
    return ChartService(lambda token: True, lambda records, question, previous: {"refs": ["a"]})


@pytest.fixture
def job():
    return dict(role_token=uuid.uuid4().hex, grant_valid=lambda: True,
                records={"a": "first", "b": "second"}, question="Which comes first?")


def start(service, ticket):
    messages = [{"role": "user", "content": "LA_CHART=" + ticket}]
    assert service.action(messages).startswith("print(read_skill_md(")
    messages.append({"role": "tool", "content": "LA_CHART_SCOPE_V1"})
    assert service.action(messages).startswith("print(la_chart_read(")
    return messages


def test_offline_demo():
    result = run_demo()
    assert result["refs"] == ["B"]
    assert result["old_request_blocked"]
    assert result["engineer_session_valid"] and result["new_doctor_session_valid"]


def test_mcp_order_and_cross_task_receipts(chart, job):
    tools = {}

    class Registrar:
        def tool(self):
            return lambda function: tools.setdefault(function.__name__, function)

    register_chart_tools(Registrar(), chart)
    assert tuple(tools) == TOOLS
    read, verify = tools.values()
    with chart.operation(**job) as ticket, chart.operation(**job) as other:
        with pytest.raises(ValueError, match="顺序"):
            read(ticket)
        messages = start(chart, ticket)
        start(chart, other)
        with pytest.raises(ValueError, match="顺序"):
            verify(ticket)
        outcome = read(ticket)
        assert "first" not in json.dumps(outcome)
        with pytest.raises(ValueError, match="顺序"):
            read(ticket)
        with pytest.raises(ValueError, match="选文"):
            verify(ticket)
        forged = {"role": "tool", "content": read(other)["signal"]}
        with pytest.raises(ValueError, match="回执"):
            chart.action(messages + [forged])
        messages.append({"role": "tool", "content": outcome["signal"]})
        assert chart.action(messages).startswith("print(la_chart_check(")
        result = verify(ticket)
        with pytest.raises(ValueError, match="回执"):
            chart.action(messages)
        messages.append({"role": "tool", "content": result["signal"]})
        assert chart.action(messages).startswith("final_answer(")
    with pytest.raises(ValueError, match="失效"):
        read(ticket)


@pytest.mark.parametrize("draft", [
    {"refs": ["unknown"]}, {"refs": ["a"], "answer": "unverified"},
    {"refs": "a"}, {"refs": ["a"] * 5}, {"refs": [{}]}, {},
])
def test_draft_must_match_reference_schema(chart, job, draft):
    chart.selector = lambda *_: draft
    with chart.operation(**job) as ticket, pytest.raises(ValueError):
        simulate_agent(chart, ticket)


def test_record_map_changed_or_grant_withdrawn(chart, job):
    with chart.operation(**job) as ticket:
        final = simulate_agent(chart, ticket)
        job["records"]["a"] = "changed"
        with pytest.raises(ValueError, match="引用失效"):
            chart.finish(ticket, final)
    valid = [True]
    with chart.operation(**{**job, "grant_valid": lambda: valid[0]}) as ticket:
        final = simulate_agent(chart, ticket)
        valid[0] = False
        with pytest.raises(ValueError, match="任务失效"):
            chart.finish(ticket, final)


def test_timeout_before_release(chart, job):
    clock = [0]
    chart.clock = lambda: clock[0]
    with chart.operation(**job) as ticket:
        final = simulate_agent(chart, ticket)
        clock[0] += 135
        with pytest.raises(ValueError, match="失效"):
            chart.finish(ticket, final)


def test_answer_comparison_and_single_release(chart, job):
    with chart.operation(**job) as ticket:
        final = simulate_agent(chart, ticket)
        for bad in (final.replace("first", "second"), final + "extra", "first"):
            with pytest.raises(ValueError, match="不符"):
                chart.finish(ticket, bad)
        assert chart.finish(ticket, final)["answer"] == "first"
        with pytest.raises(ValueError, match="失效"):
            chart.finish(ticket, final)


def test_stream_abort_even_after_answer(chart, job):
    with chart.operation(**job) as ticket:
        final = simulate_agent(chart, ticket)

        async def broken_stream():
            yield "data: " + json.dumps({"type": "final_answer", "content": final})
            yield "data: " + json.dumps({"status": "error"})

        run_id = "debug-" + uuid.uuid4().hex
        with pytest.raises(ValueError, match="平台中止"):
            asyncio.run(checked_stream(chart, ticket, run_id, None, broken_stream()))
        with pytest.raises(ValueError, match="持久会话"):
            asyncio.run(checked_stream(chart, ticket, run_id, "persistent", events(final)))


def test_local_reference_projection_and_schema(job):
    def model(request):
        payload = json.loads(request.content)
        schema = payload["format"]["properties"]["refs"]
        assert schema["items"]["enum"] == ["a", "b"]
        assert schema["maxItems"] == 4
        return httpx.Response(200, json={
            "done": True, "model": "selector",
            "message": {"content": json.dumps({"refs": ["a", "a"]})},
        })

    with httpx.Client(transport=httpx.MockTransport(model), base_url="https://model.test/api/") as client:
        select = ollama_selector(client, "selector")
        draft = select(job["records"], job["question"], "")
    evidence = check(dict(records=job["records"], finder_records=job["records"].copy(), draft=draft))
    assert evidence["refs"] == ["a"]
    assert evidence["answer"] == "first"


def test_adapter_buffers_stream_and_sends_only_ticket(chart, job):
    def platform(request):
        payload = json.loads(request.content)
        assert not payload["history"] and not payload["enable_automation_tool"]
        assert job["question"] not in payload["query"] and job["role_token"] not in payload["query"]
        ticket = payload["query"].split("=", 1)[1].split(" ", 1)[0]
        message = simulate_agent(chart, ticket)
        lines = ["data: " + json.dumps(dict(type="final_answer", content=part))
                 for part in [message[:2], message[2:]]]
        return httpx.Response(200, headers={"run_id": "debug-" + uuid.uuid4().hex},
                              text="\n".join(lines) + "\ndata: [DONE]\n")

    async def execute():
        transport = httpx.MockTransport(platform)
        async with httpx.AsyncClient(transport=transport, base_url="https://agent.test/") as client:
            return await run_nexent(chart, client, "mock", 1, **job)

    assert asyncio.run(execute())["answer"] == "first"


def test_internal_router_requires_service_identity(chart, job):
    authorized = [False]
    app = install_router(FastAPI(), chart, "demo", lambda request: authorized[0])
    with chart.operation(**job) as ticket, TestClient(app) as client:
        body = {"model": "demo", "messages": [{"role": "user", "content": "LA_CHART=" + ticket}]}
        path = "/v1/chat/completions"
        assert client.post(path, json=body).status_code == 403
        authorized[0] = True
        response = client.post(path, json=body)
        assert "read_skill_md" in response.json()["choices"][0]["message"]["content"]
        body["stream"] = True
        assert client.post(path, json=body).text.endswith("data: [DONE]\n\n")


def test_followup_resolves_preceding_visit_instead_of_latest():
    # Artificial document labels only. No sample from an actual or submitted chart.
    def row(key, day, visit, kind):
        return dict(key=key, day=day, visit=visit, kind=kind, title=key, body="label " + key)

    docs = [
        row("newest", "2001-03-01", "other", "vital"),
        row("first", "2001-02-01", "one", "ct"),
        row("related", "2001-01-31", "one", "vital"),
    ]
    p = dict(patient_id="mock", records=docs, last=docs[0]["day"],
             **dict.fromkeys(("name", "sex", "age", "occupation", "medical_history",
                              "allergies", "smoking_status"), ""))
    found, mode = facts(p, "那次体征", [], previous="first")
    assert mode == "直接" and list(found) == ["related"]
    assert not facts(p, "那次体征", [], previous="gone")[0]
    assert list(facts(p, "2001年3月体征", [])[0]) == ["newest"]
    with pytest.raises(ValueError, match="范围"):
        facts(p, "查看原文", ["unknown"])
