"""Ticketed MCP workflows for update review and asset governance.

The service owner supplies session validation, an isolated catalogue reader
and immutable preview inputs. No database credentials or write handles here.
"""

from collections import Counter
from contextlib import contextmanager
import hashlib
import json
import re
import secrets
import threading
import time

from .server import digest, require
from .update_agent import UpdateAgent

UPDATE = ("la_update_read", "la_update_resolve", "la_update_compare", "la_update_prepare")
ASSETS = ("asset_register", "graph_construct", "graph_quality_check")
TERMS = ("ontology_discover", "ontology_simulate", "ontology_publish", "ontology_rollback")
PLANS = {
    "update": (UPDATE, "LA_UPDATE_REVIEW_V1"),
    "assets": (ASSETS, "LA_ASSET_V1"),
    "simulate": (TERMS[:2], "LA_LEX_V1"),
    "publish": (TERMS[2:3], "LA_LEX_V1"),
    "rollback": (TERMS[3:], "LA_LEX_V1"),
}


class Operations:
    """Only trusted application code can allocate a task or change its plan."""

    def __init__(self, clock=time.monotonic):
        self.pending = {}
        self.lock = threading.RLock()
        self.clock = clock

    @contextmanager
    def job(self, kind, valid, handler):
        plan, marker = PLANS[kind]
        ticket = secrets.token_hex(16)
        require(valid(), "会话无效")
        with self.lock:
            self.pending[ticket] = dict(
                plan=plan,
                marker=marker,
                valid=valid,
                handler=handler,
                deadline=self.clock() + (225 if kind == "update" else 150),
                receipts=[],
                expected=None,
                results={},
                prefix="UPD" if kind == "update" else "GOV",
            )
        try:
            yield ticket
        finally:
            with self.lock:
                self.pending.pop(ticket, None)

    def _task(self, ticket):
        item = self.pending.get(ticket)
        require(item and self.clock() < item["deadline"] and item["valid"](), "任务失效")
        return item

    def advance(self, ticket, signal):
        """Consume the loaded skill marker or the previous tool's receipt."""
        with self.lock:
            item = self._task(ticket)
            require(item["expected"] is None, "上一步尚未确认")
            receipts = item["receipts"]
            expected = item["marker"] if not receipts else item["prefix"] + "_OK_" + receipts[-1]
            require(signal == expected, "技能或工具回执不符")
            index = len(receipts)
            if index == len(item["plan"]):
                item["expected"] = "finished"
                return item["prefix"] + "_DONE_" + receipts[-1]
            item["expected"] = item["plan"][index]
            return item["expected"]

    def step(self, ticket, name):
        with self.lock:
            item = self._task(ticket)
            index = len(item["receipts"])
            require(
                index < len(item["plan"])
                and item["plan"][index] == name
                and item["expected"] == name,
                "步骤不符",
            )
            item["expected"] = "running"
        # Document parsing may be slow. Do not hold a global lock while it runs.
        # A failed call cannot be retried on an already-mutated job.
        result = item["handler"](name)
        with self.lock:
            require(self._task(ticket) is item and index == len(item["receipts"]), "任务已撤销")
            receipt = digest([ticket, name, result, item["receipts"]])[:24]
            item["receipts"].append(receipt)
            item["results"][name] = result
            item["expected"] = None
            return {
                "signal": item["prefix"] + "_OK_" + receipt,
                "tool": name,
                "digest": digest(result),
            }

    def finish(self, ticket, marker):
        with self.lock:
            item = self._task(ticket)
            require(
                item["expected"] == "finished"
                and marker == item["prefix"] + "_DONE_" + item["receipts"][-1],
                "缺少最终回执",
            )
            del self.pending[ticket]
            return item["results"]


def update_handler(files, valid, catalog, resolver=None):
    """Bind file bytes and a catalogue callback locally, outside model input."""
    job = {"agent": UpdateAgent(valid, resolver=resolver), "files": tuple(files)}
    return lambda name: apply_update(name, job, catalog)


def apply_update(name, j, catalog):
    agent = j["agent"]
    if name == UPDATE[0]:
        for i, (ext, data) in enumerate(j["files"], 1):
            require(agent.valid(), "授权已结束")
            agent.read(i, ext, data)
        return dict(
            files=len(agent.files),
            read=sum(not f["error"] for f in agent.files),
            units=sum(f["units"] for f in agent.files),
            sources=digest([f["fingerprint"] for f in agent.files]),
        )
    if name == UPDATE[1]:
        if agent.backlog:
            agent.reason()
        return dict(
            candidates=len(agent.pending),
            ambiguous=len(agent.backlog),
            unresolved=agent.counts["unresolved"],
        )
    if name == UPDATE[2]:
        plan = agent.plan(catalog())
        j["plan_digest"] = digest(plan)
        return dict(base=plan["base"], candidates=len(plan["rows"]), checksum=j["plan_digest"])
    require(name == UPDATE[3], "没有此工具")
    plan = agent.plan(catalog())
    require(j["plan_digest"] == digest(plan), "送审期间版本或候选已变化")
    for row, file, place, method, clip in plan["rows"]:
        k = file["index"] - 1
        require(
            place
            and method
            and clip
            and row["operation"] == "save"
            and row["subject"] in clip
            and row["target"] in clip
            and file["fingerprint"] == hashlib.sha256(j["files"][k][1]).hexdigest(),
            "来源核验未通过",
        )
    j["prepared"] = j["plan_digest"]
    return dict(
        review=len(plan["rows"]),
        terms=sum(r[0]["kind"] == "term" for r in plan["rows"]),
        evidence=digest([agent.batch, j["prepared"]]),
    )


def review(d):
    require(not d["private"] and not d["versions"], "禁止引入外部影像关系")
    nodes = {n[0]: n[1:] for n in d["nodes"]}
    require(len(nodes) == len(d["nodes"]), "重复节点")
    public = {"study", "plane", "seg", "sr"}
    for x, r, y, l in d["edges"]:
        require(
            x in nodes
            and y in nodes
            and nodes[x][1] == nodes[y][1]
            and ((nodes[x][0] in public) == (nodes[y][0] in public) == (l == 3)),
            "跨档案或跨数据域连边",
        )
    require(
        not re.search(
            r"SYN-|CT-[0-9A-F]{12}|ROW-\d+|[A-Za-z]:[/\\]|1\.2\.840\.|illustrated_by|has_annotation",
            json.dumps(d),
        ),
        "图谱含有受限标识",
    )
    counts = Counter()
    for row in d["checks"]:
        counts[row["severity"]] += row["count"]
    require(not counts["error"], "存在结构错误，不更新图谱")
    return dict(
        errors=0,
        review=counts["review"],
        rules=len(d["checks"]),
        pending={
            x["name"]: x["count"] for x in d["checks"] if x["severity"] == "review" and x["count"]
        },
    )


def replay(before, after):
    """Compare the same ordered synthetic cohort with and without a mapping."""
    require(len(before) == len(after), "两次试算的样本数不同")
    changes = Counter((x, y) for x, y in zip(before, after) if x != y)
    return dict(
        cohort=len(before),
        base=before.count("candidate"),
        trial=after.count("candidate"),
        changes=[[x, y, z] for (x, y), z in sorted(changes.items())],
        before=dict(Counter(before)),
        after=dict(Counter(after)),
    )


def asset_handler(graph):
    """Check an already constructed in-memory graph, never patient files."""

    def handle(name):
        if name == ASSETS[0]:
            return dict(types=dict(Counter(node[1] for node in graph["nodes"])))
        if name == ASSETS[1]:
            return dict(nodes=len(graph["nodes"]), edges=len(graph["edges"]))
        require(name == ASSETS[2], "步骤不符")
        return review(graph)

    return handle


def ontology_handler(discover, simulate, *, confirmed=None):
    """Prepare only. The confirmation must come from the trusted host, not MCP."""
    state = {}

    def handle(name):
        if name == TERMS[0]:
            term = state["term"] = discover()
            return {k: v for k, v in term.items() if k != "stamp"}
        if name == TERMS[1]:
            return replay(*simulate(state["term"]))
        require(
            confirmed and name == "ontology_" + confirmed["kind"] and name in TERMS[2:],
            "需要对应的人工确认",
        )
        term = discover()
        require(confirmed["stamp"] == term["stamp"], "来源已改变，需重新预演")
        result = replay(*simulate(term))
        require(confirmed["preview"] == result, "预演结果已改变")
        return dict(
            version=confirmed["version"] + 1,
            enabled=name == TERMS[2],
            live=result["trial" if name == TERMS[2] else "base"],
        )

    return handle


def register_operation_tools(mcp, service, *, role):
    """Call on separate MCP instances for the update and governance roles."""
    require(role in ("update", "governance"), "未知角色")
    if role == "update":

        @mcp.tool()
        def la_update_read(ticket: str) -> dict:
            """按一次性票据解析已上传文件，提取表格行和可定位的语句。"""
            return service.step(ticket, "la_update_read")

        @mcp.tool()
        def la_update_resolve(ticket: str) -> dict:
            """提取概念关系和术语映射，若提供了本地解析器则核对歧义短句与原文。"""
            return service.step(ticket, "la_update_resolve")

        @mcp.tool()
        def la_update_compare(ticket: str) -> dict:
            """比对当前生效版本和待审记录，检查重复项、别名冲突和层级循环。"""
            return service.step(ticket, "la_update_compare")

        @mcp.tool()
        def la_update_prepare(ticket: str) -> dict:
            """复核文件指纹及原文，生成待审清单摘要。该工具无权通过或发布变更。"""
            return service.step(ticket, "la_update_prepare")

    else:

        @mcp.tool()
        def asset_register(ticket: str) -> dict:
            """登记当前合成图的资产类型和数量。"""
            return service.step(ticket, "asset_register")

        @mcp.tool()
        def graph_construct(ticket: str) -> dict:
            """接收调用方构建的合成关系图，汇总节点和边数。"""
            return service.step(ticket, "graph_construct")

        @mcp.tool()
        def graph_quality_check(ticket: str) -> dict:
            """检查记录版本、节点归属、关系端点和待审条目。"""
            return service.step(ticket, "graph_quality_check")

        @mcp.tool()
        def ontology_discover(ticket: str) -> dict:
            """从宿主注入的合成术语发现函数取得候选摘要。"""
            return service.step(ticket, "ontology_discover")

        @mcp.tool()
        def ontology_simulate(ticket: str) -> dict:
            """对同一批合成档案按有无候选映射分别回放条件。"""
            return service.step(ticket, "ontology_simulate")

        @mcp.tool()
        def ontology_publish(ticket: str) -> dict:
            """校验宿主提供的确认信息并拟定演示词表发布，不直接写入。"""
            return service.step(ticket, "ontology_publish")

        @mcp.tool()
        def ontology_rollback(ticket: str) -> dict:
            """校验宿主提供的确认信息并拟定演示词表回滚，不直接写入。"""
            return service.step(ticket, "ontology_rollback")
