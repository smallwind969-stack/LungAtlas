"""Small, hand-labelled challenge set. Synthetic labels only, no model or data download.

The legacy projection is specific to this one question and this input domain.
It implements the ordering and scope rule in b5996a5 lungatlas/answers.py.
No accuracy or clinical inference can be made from these constructed cases.
"""

from collections import Counter
from dataclasses import dataclass

from .answers import visit_plan


QUESTION = "那次的体征怎么样？"
ANCHOR = "report"
DAY = "2001-01-12"
BEFORE = "2001-01-11"
AFTER = "2001-02-16"


@dataclass(frozen=True)
class Case:
    name: str
    rows: tuple[dict, ...]
    scope: tuple[str, ...]
    answer: str | None
    choices: tuple[str, ...]


def record(key, visit, day=DAY, kind="vital"):
    return dict(key=key, visit=visit, day=day, kind=kind, title="演示记录", body="sample-" + key)


def case(name, *vitals, visit="A", scope=(), answer=None, choices=(), deleted=False):
    rows = list(vitals)
    if not deleted:
        rows.append(record(ANCHOR, visit, DAY, "ct"))
    rows.sort(key=lambda row: row["day"], reverse=True)
    return Case(name, tuple(rows), scope, answer, choices)


def cases():
    """Each scenario changes a clinically relevant linkage or authorization condition.

    Default expectation is refusal. An answer requires one exact visit.
    Ambiguous cases list the entire expected set, never just a count.
    """
    same = record("same", "A")
    cross = record("cross", "A", BEFORE)
    other = record("other", "B")
    future = record("future", "C", AFTER)
    unknown = record("unknown", "")
    return (
        case("同日同次", same, answer="same"),
        case("跨日同次且后来又就诊", future, cross, answer="cross"),
        case("报告日另有就诊", other, cross, answer="cross"),
        case("同日异号且同次记录排在后面", other, same, answer="same"),
        case("同日缺号和同次跨日并存", unknown, cross, answer="cross"),
        case("同次多条但仅授权其中一条", same, cross, scope=(ANCHOR, "cross"), answer="cross"),
        case("同次两条体征", same, cross, choices=("same", "cross")),
        case("报告无号且同日两次就诊", same, other, visit="", choices=("same", "other")),
        case("体征缺号且同日还有明确异号", other, unknown, choices=("unknown",)),
        case("报告和体征都无号", unknown, visit="", choices=("unknown",)),
        case("只有同日异号", other),
        case("只有别次的最新记录", future),
        case("未授权报告", same, scope=("same",)),
        case("未授权同次体征", same, other, scope=(ANCHOR, "other")),
        case("旧报告被移除", future, cross, deleted=True),
        case("缺号且日期也不同", cross, visit=""),
    )


def legacy(case):
    """Equivalent on this fixture set to calling old facts(p, QUESTION, scope, ANCHOR).

    A selected scope bypassed visit linkage. Without it, the newest record
    satisfying either date or encounter won, even when its visit conflicted.
    """
    rows = [r for r in case.rows if not case.scope or r["key"] in case.scope]
    if not case.scope:
        hit = next((r for r in rows if r["key"] == ANCHOR), None)
        if not hit:
            return "blocked", ()
        rows = [
            r
            for r in rows
            if r["day"] == hit["day"] or (hit["visit"] and r["visit"] == hit["visit"])
        ]
    first = next((r for r in rows if r["kind"] == "vital"), None)
    return ("direct", (first["key"],)) if first else ("blocked", ())


def current(case):
    # Empty UI selection historically means all documents in this host-provided fixture.
    allowed = set(case.scope) if case.scope else {r["key"] for r in case.rows}
    return visit_plan({"records": case.rows}, QUESTION, allowed, ANCHOR)


def score(case, status, keys):
    if status == "direct":
        if case.choices:
            return "未经确认直出"
        if not case.answer:
            return "应拒未拒"
        return "答对" if keys == (case.answer,) else "错取"
    if status == "clarify":
        return "正确澄清" if keys and keys == case.choices else "澄清不符"
    if status == "blocked" and not keys:
        return "正确拒答" if not case.answer and not case.choices else "误拒答"
    raise ValueError("Unexpected outcome")


def compare():
    rows = []
    for fixture in cases():
        left, right = legacy(fixture), current(fixture)
        rows.append(
            dict(
                name=fixture.name,
                legacy=score(fixture, *left),
                new=score(fixture, *right),
                legacy_keys=left[1],
                new_keys=right[1],
            )
        )
    return rows


if __name__ == "__main__":
    output = compare()
    print("场景 | 旧规则 | 新规则 | 原记录 → 新记录或待选项")
    for r in output:
        left = ", ".join(r["legacy_keys"]) or "—"
        right = ", ".join(r["new_keys"]) or "—"
        print(f'{r["name"]} | {r["legacy"]} | {r["new"]} | {left} → {right}')
    for field, label in (("legacy", "旧规则"), ("new", "新规则")):
        counts = Counter(r[field] for r in output)
        errors = counts["错取"] + counts["未经确认直出"] + counts["应拒未拒"]
        print(
            label,
            f"不当直接返回 {errors}  |",
            "  ".join(
                f"{k} {counts[k]}"
                for k in (
                    "答对",
                    "错取",
                    "未经确认直出",
                    "应拒未拒",
                    "正确澄清",
                    "正确拒答",
                    "误拒答",
                    "澄清不符",
                )
            ),
        )
