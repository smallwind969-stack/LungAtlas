"""Conflict checks shared by the preview and review stages. No storage or accounts."""

import re
import unicodedata
from fastapi import HTTPException

REL = {
    "is_a": "属于",
    "part_of": "组成部分",
    "related": "相关",
    "maps": "映射到",
    "observed_at": "记录部位",
}


def need(ok, msg, code=422):
    if not ok:
        raise HTTPException(code, msg)


def norm(s):
    return unicodedata.normalize("NFKC", s).strip()


def key(s):
    return " ".join(norm(s).casefold().split())


def active(data):
    return [r for r in data["items"] if r["live"]]


def parse(item):
    need(
        type(item) is dict
        and set(item)
        == {"kind", "subject", "relation", "target", "source", "previous", "operation"},
        "请检查变更字段",
    )
    need(
        type(item["previous"]) is int
        and 0 <= item["previous"] < 2**62
        and all(type(v) is str for k, v in item.items() if k != "previous"),
        "变更字段格式不正确",
    )
    row = {k: (norm(v) if k != "previous" else v) for k, v in item.items()}
    need(
        row["kind"] in ("graph", "term")
        and row["relation"] in REL
        and ((row["kind"] == "term") == (row["relation"] == "maps")),
        "关系与变更类型不一致",
    )
    need(
        row["operation"] == "save" or (row["operation"] == "remove" and row["previous"]),
        "请选择要停用的条目",
    )
    for name in ("subject", "target"):
        need(
            re.fullmatch(r"[\w\u3400-\u9fff][\w\u3400-\u9fff \-+./()·]{0,47}", row[name])
            and re.search(r"[a-zA-Z\u3400-\u9fff]", row[name]),
            "概念或术语需为 1 至 48 个有效字符",
        )
    need(
        2 <= len(row["source"]) <= 150 and not re.search(r"[\x00-\x1f<>]", row["source"]),
        "请填写 2 至 150 字的来源依据",
    )
    need(
        not re.search(
            r"(?:SYN|ENG|ROW|CT)-[0-9A-F]{3,}|\d{10,}|身份证|病案号|患者姓名|联系电话|[a-z]:\\|@",
            " ".join(row[x] for x in ("subject", "target", "source")),
            re.I,
        ),
        "请移除个人标识、联系方式或本机路径",
    )
    need(key(row["subject"]) != key(row["target"]), "起点和终点不能相同")
    return row


def identity(row):
    return key(row["subject"]), row["relation"], key(row["target"])


def check(row, items):
    previous = row["previous"]
    old = next((r for r in items if r["id"] == previous and r["live"]), None)
    if previous:
        need(old and old["kind"] == row["kind"], "原条目已变更，请刷新列表", 409)
        if row["operation"] == "remove":
            need(identity(old) == identity(row), "停用对象与原条目不符")
            return
        need(identity(old) != identity(row) or old["source"] != row["source"], "内容和依据没有变化")
    current = [r for r in items if r["live"] and r["id"] != previous]
    a, rel, b = identity(row)
    aliases = {key(x["subject"]) for x in current if x["kind"] == "term"}
    concepts = {key(x["target"]) for x in current} | {
        key(x["subject"]) for x in current if x["kind"] == "graph"
    }
    need(not any(identity(r) == (a, rel, b) for r in current), "该条目已生效", 409)
    need(
        a not in aliases and b not in aliases and (rel != "maps" or a not in concepts),
        "别名已绑定或与标准概念冲突，请使用标准名称或修改原条目",
        409,
    )
    if rel in ("is_a", "part_of"):
        links = {}
        for r in current:
            x, t, y = identity(r)
            if t == rel:
                links.setdefault(x, set()).add(y)
        stack = [b]
        seen = set()
        while stack:
            x = stack.pop()
            need(x != a, "此更新将造成循环关系", 409)
            if x not in seen:
                seen.add(x)
                stack.extend(links.get(x, ()))
    if rel == "related":
        need(not any(identity(r) == (b, rel, a) for r in current), "该相关关系已存在", 409)


def ensure_available(row, items, pending):
    check(row, items)
    for p in pending:
        need(
            not (
                (row["previous"] and p["previous"] == row["previous"])
                or identity(row) == identity(p)
                or (row["kind"] == p["kind"] == "term" and key(row["subject"]) == key(p["subject"]))
            ),
            "同一条目已有待审申请，请勿重复提交",
            409,
        )
