"""Replay the HTTP boundary in-process. Never expose a server or a capability."""
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from .bridge import checked_stream
from .demo import events, simulate_agent
from .grants import Grants
from .role_access import Gate, Policy
from .server import ChartService


def run():
    policy = Policy()
    admin, doctor, engineer = [Gate(r, policy) for r in ("admin", "doctor", "engineer")]
    doctor_app, engineer_app = FastAPI(), FastAPI()
    doctor.install(doctor_app)
    engineer.install(engineer_app)
    service = ChartService(doctor.valid, lambda *_: {"refs": ["B"]})
    rows = []

    with TemporaryDirectory() as folder:
        passes = Grants(Path(folder) / "demo.db", admin, doctor)
        admin_session = admin.issue()
        revision = ""
        handle = ""

        def allowed():
            return {"demo"}

        def sign_in(client):
            nonlocal revision, handle
            token = doctor.issue()
            grant = passes.change("demo", "labels", revision, "issue", admin_session)
            revision = grant["revision"]
            _, handle = passes.redeem(grant["code"], "labels", token, allowed)
            client.cookies.set(doctor.cookie, token)

        @doctor_app.get("/answer")
        async def answer(request: Request, scenario: str):
            token = request.state.role_token
            current_handle, current_revision = handle, revision

            def authorized():
                return passes.current(token, "labels", allowed, current_handle, current_revision)

            with service.operation(
                role_token=token, grant_valid=authorized, records={"A": "yellow", "B": "blue"},
                question="Which label is blue?",
            ) as ticket:
                final = simulate_agent(service, ticket)
                if scenario == "alter":
                    final = final.replace("blue", "red")
                try:
                    result = await checked_stream(
                        service, ticket, "debug-" + uuid4().hex, None, events(final)
                    )
                except ValueError as exc:
                    if scenario != "alter" or "平台返回文本" not in str(exc):
                        raise
                    return Response(status_code=409)
                if scenario == "rotate":
                    # Controlled test hook between text verification and HTTP release.
                    policy.set_enabled("doctor", False)
                    policy.set_enabled("doctor", True)
                return Response(result["answer"], media_type="text/plain")

        def capture(label, response):
            rows.append((label, response.status_code, len(response.content), response.text))

        with TestClient(doctor_app) as d, TestClient(engineer_app) as e:
            sign_in(d)
            e.cookies.set(engineer.cookie, engineer.issue())
            capture("正常会诊", d.get("/answer?scenario=ok"))
            capture("平台改写原文", d.get("/answer?scenario=alter"))
            capture("发送前撤权再恢复", d.get("/answer?scenario=rotate"))
            capture("医生沿用旧会话", d.get("/session/check"))
            capture("工程师检查会话", e.get("/session/check"))
            sign_in(d)
            capture("医生重新登录并获授权", d.get("/answer?scenario=ok"))
    return rows


if __name__ == "__main__":
    for event, status, size, content in run():
        print(f"{event}  HTTP {status}  {size} B  {content or '—'}")
