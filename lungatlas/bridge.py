"""Nexent adapters. No service runs or contacts a network on import."""
import json
import re
import time
import uuid

from .server import require


def request_body(ticket, agent_id, version_no):
    """Do not include the question, selected record text or seat credentials here."""
    return dict(agent_id=agent_id, version_no=version_no, is_debug=True, history=[],
                enable_automation_tool=False,
                query="LA_CHART=" + ticket + " 读取会诊技能，按本轮任务回答合成档案问题并核验来源。")


async def checked_stream(service, ticket, run_id, conversation_id, lines):
    """Buffer Nexent's single-line JSON events until every release condition passes."""
    require(not conversation_id, "不使用持久会话")
    require(re.fullmatch("debug-[a-f0-9]{32}", run_id or ""), "未收到临时运行编号")
    parts = []
    async for line in lines:
        if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
            continue
        event = json.loads(line[5:])
        kind = event.get("type", "")
        if kind in ("error", "max_steps_reached", "conversation_created") or event.get("status") == "error":
            raise ValueError("平台中止")
        if kind == "final_answer":
            parts.append(str(event.get("content", "")))
    return service.finish(ticket, "".join(parts))


async def run_nexent(service, client, agent_id, version_no, **job):
    """Use an injected, authenticated httpx.AsyncClient with a trusted base URL.

    The local deployment's 'agent/run' contract must be supported. The prompt
    contains a capability, and the verified answer also traverses the platform.
    Use only synthetic data. This is not a production deployment.
    """
    with service.operation(**job) as ticket:
        body = request_body(ticket, agent_id, version_no)
        async with client.stream("POST", "agent/run", json=body, timeout=115) as response:
            response.raise_for_status()
            return await checked_stream(
                service, ticket, response.headers.get("run_id"),
                response.headers.get("conversation_id"), response.aiter_lines(),
            )


def install_router(app, service, model, authorize):
    """Install an internal adapter on a dedicated FastAPI app.

    authorize(request) must validate the trusted service identity. Browser users
    should only receive the checked result of run_nexent, never these chunks.
    """
    from fastapi import HTTPException, Request
    from fastapi.responses import StreamingResponse

    @app.post("/v1/chat/completions")
    def completion(body: dict, request: Request):
        if authorize(request) is not True:
            raise HTTPException(403)
        if body.get("model") != model:
            raise HTTPException(404)
        try:
            code = service.action(body["messages"])
        except (ValueError, KeyError, TypeError, PermissionError):
            raise HTTPException(409, "任务未完成") from None
        if body.get("response_format"):
            reply = json.dumps({"thought": "", "code": code}, ensure_ascii=False)
        else:
            reply = "<code>\n" + code + "\n</code>"
        base = dict(id="chatcmpl-" + uuid.uuid4().hex, model=model, created=int(time.time()))
        if not body.get("stream"):
            choice = dict(index=0, message=dict(role="assistant", content=reply), finish_reason="stop")
            return {**base, "object": "chat.completion", "choices": [choice]}

        def stream():
            for delta, stop in [({"role": "assistant"}, None), ({"content": reply}, None), ({}, "stop")]:
                yield "data: " + json.dumps({
                    **base, "object": "chat.completion.chunk",
                    "choices": [dict(index=0, delta=delta, finish_reason=stop)],
                }, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    return app
