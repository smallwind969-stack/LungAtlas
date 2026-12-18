"""Exercise the real workflow on two artificial labels, no credentials or network."""
import ast
import asyncio
import json
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

from .bridge import checked_stream, request_body
from .grants import Grants
from .role_access import Gate, Policy
from .server import ChartService, TOOLS


def simulate_agent(service, ticket):
    """Simulate Nexent's dispatch only. Never execute the model adapter's code."""
    query = request_body(ticket, "demo", 1)["query"]
    messages = [{"role": "user", "content": query}]
    if not service.action(messages).startswith("print(read_skill_md("):
        raise RuntimeError("Expected the chart skill")
    messages.append({"role": "tool", "content": "LA_CHART_SCOPE_V1"})
    for name in TOOLS:
        if service.action(messages) != f"print({name}(ticket={ticket!r}))":
            raise RuntimeError("Unexpected tool dispatch")
        outcome = service.step(ticket, name)
        messages.append({"role": "tool", "content": json.dumps(outcome)})
    final = service.action(messages)
    if not final.startswith("final_answer(") or not final.endswith(")"):
        raise RuntimeError("Expected final_answer")
    return ast.literal_eval(final[len("final_answer("):-1])


async def events(final):
    """Simulate fragmented final_answer events using the Nexent wire format."""
    for chunk in (final[:3], final[3:]):
        yield "data: " + json.dumps(dict(type="final_answer", content=chunk))
    yield "data: [DONE]"


async def demo():
    policy = Policy()
    admin, doctor, engineer = [Gate(role, policy) for role in ("admin", "doctor", "engineer")]
    admin_token, doctor_token, engineer_token = admin.issue(), doctor.issue(), engineer.issue()
    with TemporaryDirectory() as folder:
        grants = Grants(Path(folder) / "temporary.sqlite3", admin, doctor)
        issued = grants.change("sample", "demo", "", "issue", admin_token)
        _, handle = grants.redeem(issued["code"], "demo", doctor_token, lambda: {"sample"})

        def grant_valid():
            return bool(grants.current(doctor_token, "demo", lambda: {"sample"},
                                       handle, issued["revision"]))

        # A local deterministic selector takes the place of a model.
        service = ChartService(doctor.valid, lambda records, question, previous: {"refs": ["B"]})
        job = dict(role_token=doctor_token, grant_valid=grant_valid, question="哪个标签标记为蓝色？",
                   records={"A": "演示标签 A · 黄色", "B": "演示标签 B · 蓝色"})
        with service.operation(**job) as ticket:
            final = simulate_agent(service, ticket)
            checked = await checked_stream(service, ticket, "debug-" + uuid.uuid4().hex,
                                           None, events(final))
        with service.operation(**job) as ticket:
            final = simulate_agent(service, ticket)
            policy.set_enabled("doctor", False)
            policy.set_enabled("doctor", True)
            try:
                service.finish(ticket, final)
            except ValueError as error:
                if str(error) != "任务失效":
                    raise
            else:
                raise AssertionError("Stale operation was not rejected")
        return {
            "tools": list(TOOLS),
            "answer": checked["answer"],
            "refs": checked["refs"],
            "old_request_blocked": True,
            "engineer_session_valid": engineer.valid(engineer_token),
            "new_doctor_session_valid": doctor.valid(doctor.issue()),
        }


def run_demo():
    return asyncio.run(demo())


if __name__ == "__main__":
    print(json.dumps(run_demo(), ensure_ascii=False, indent=2))
