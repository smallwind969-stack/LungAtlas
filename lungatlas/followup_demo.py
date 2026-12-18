"""A local, synthetic doctor's confirmation using FastAPI and temporary SQLite."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import FastAPI
from fastapi.testclient import TestClient

from .followup_eval import QUESTION, ANCHOR, DAY, record
from .followups import ChartView, Decisions, Followups, install_followups
from .grants import Grants
from .role_access import Gate, Policy


def run(number=2):
    policy = Policy()
    admin, doctor = Gate("admin", policy), Gate("doctor", policy)
    token = doctor.issue()
    with TemporaryDirectory() as folder:
        grants = Grants(Path(folder) / "access.sqlite3", admin, doctor)
        issue = grants.change("fixture", "demo", "", "issue", admin.issue())
        _, handle = grants.redeem(issue["code"], "demo", token, lambda: {"fixture"})
        totals = Decisions(Path(folder) / "totals.sqlite3")
        rows = [
            record(ANCHOR, "visit-A", DAY, "ct"),
            dict(record("1530", "visit-A"), time="15:30"),
            dict(record("other", "visit-B"), time="13:20"),
            dict(record("0915", "visit-A"), time="09:15"),
        ]

        def open_chart(session):
            grant = grants.current(session, "demo", lambda: {"fixture"}, handle, issue["revision"])
            return ChartView(
                {"patient_id": "fixture", "records": rows},
                frozenset(r["key"] for r in rows),
                ANCHOR,
                grant,
            )

        service = Followups(doctor, open_chart, totals)
        app = FastAPI()
        doctor.install(app)
        install_followups(app, service)
        with TestClient(app) as client:
            client.cookies.set(doctor.cookie, token)
            preview = client.post("/followups", json={"question": QUESTION})
            plan = preview.raise_for_status().json()
            choices = plan["choices"]
            if number is None:
                print("合成示例 · 已查看就诊 A 的 CT 报告。追问「那次的体征怎么样？」")
                print("同日 13:20 的记录属于就诊 B，列表只显示本次候选。")
                for ordinal, row in enumerate(choices, 1):
                    print(
                        f"{ordinal}. {row['day']} {row['time']}  体征  档案内第 {row['position']} 条"
                    )
                value = input("确认要查看的记录序号，直接回车取消 > ").strip()
                if value not in {str(i) for i in range(1, len(choices) + 1)}:
                    return None
                number = int(value)
            params = {"ticket": plan["ticket"], "number": number}
            answer = client.post("/followups/confirm", json=params).raise_for_status().json()
            retry = client.post("/followups/confirm", json=params)
            return {
                "choices": choices,
                "confirmed": answer,
                "repeat": retry.status_code,
                "counts": totals.totals(),
            }


if __name__ == "__main__":
    cli = ArgumentParser(description="选择同一次就诊中的一条合成体征")
    cli.add_argument("--pick", type=int, choices=(1, 2), help="跳过交互，直接确认候选序号")
    result = run(cli.parse_args().pick)
    if result:
        print(result["confirmed"]["answer"])
        print("重复使用同一张确认票，HTTP", result["repeat"])
        print("SQLite 决策计数", result["counts"])
    else:
        print("本次未确认，没有输出正文。")
