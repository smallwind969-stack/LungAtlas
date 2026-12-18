"""Ticketed chart workflow. All model and authorization dependencies are injected."""
import hashlib
import json
import re
import secrets
import threading
import time
from contextlib import contextmanager

from .answers import check


TOOLS = ("la_chart_read", "la_chart_check")
SKILL = "lungatlas-chart-qa"


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def require(value, reason):
    if not value:
        raise ValueError(reason)


def text(message):
    value = message.get("content", "")
    if isinstance(value, str):
        return value
    return "\n".join(p.get("text", "") for p in value or [] if isinstance(p, dict))


class ChartService:
    """One process owns its pending tickets. Inject only a trusted local selector.

    valid_session(role_token) and grant_valid() check separate revocation domains.
    selector(snapshot, question, previous) must return a dictionary with only refs.
    """

    def __init__(self, valid_session, selector, *, clock=time.monotonic, skill=SKILL):
        self.valid_session = valid_session
        self.selector = selector
        self.clock = clock
        self.skill = skill
        self._pending = {}
        self._lock = threading.RLock()

    @contextmanager
    def operation(self, *, role_token, grant_valid, records, question, previous=""):
        """Bind a strictly scoped, already authorized record map for one run.

        Keep the caller's map live for the second comparison. All values must be
        strings. The selection at intake is also pinned by digest.
        """
        require(self.valid_session(role_token) and grant_valid(), "任务失效")
        require(isinstance(records, dict) and records and all(
            isinstance(k, str) and isinstance(v, str) for k, v in records.items()
        ), "档案格式无效")
        token = secrets.token_hex(16)
        job = dict(role_token=role_token, grant_valid=grant_valid, started=self.clock(),
                   finder_records=records, intake=digest(records), steps=[],
                   question=question, previous=previous, turn=threading.Lock())
        with self._lock:
            self._pending[token] = job
        try:
            yield token
        finally:
            with self._lock:
                self._pending.pop(token, None)

    def _task(self, token):
        job = self._pending.get(token)
        require(job and self.valid_session(job["role_token"]) and job["grant_valid"]()
                and self.clock() - job["started"] < 135, "任务失效")
        require(digest(job["finder_records"]) == job["intake"], "档案引用失效")
        return job

    def step(self, ticket, name):
        """MCP boundary. Exactly one read followed by one check per ticket."""
        with self._lock:
            job = self._task(ticket)
            steps = job["steps"]
            require(job.get("skill") and len(steps) < len(TOOLS)
                    and TOOLS[len(steps)] == name, "工具顺序异常")
            if name == TOOLS[0]:
                job["records"] = job["finder_records"].copy()
                payload = {"ct_links": [], "ids": list(job["records"]),
                           "hash": digest(job["records"])}
            else:
                require("draft" in job, "缺少本次选文")
                job["result"] = check(job)
                payload = {"mode": job["result"]["mode"], "refs": job["result"]["refs"],
                           "hash": digest(job["result"])}
            receipt = digest([ticket, name, payload, steps])[:24]
            steps.append({"name": name, "receipt": receipt})
            return {"signal": "CHART_OK_" + receipt, **payload}

    def action(self, messages):
        """Produce the next Nexent action from the tool history for this job."""
        history = [(m.get("role"), text(m)) for m in messages]
        tickets = {t for role, s in history if role == "user"
                   for t in re.findall(r"LA_CHART=([a-f0-9]{32})\b", s)}
        require(len(tickets) == 1, "未取得唯一任务票")
        token = tickets.pop()
        seen = "\n".join(
            s if role == "tool" else s.split("\noutcome:", 1)[1]
            for role, s in history if role == "tool" or
            (role == "assistant" and "<completed_action_history" in s and "\noutcome:" in s)
        )
        with self._lock:
            job = self._task(token)
        # A slow selector for one chart must not block all other charts.
        with job["turn"]:
            with self._lock:
                self._task(token)
                if "LA_CHART_SCOPE_V1" not in seen and not job.get("skill"):
                    return f"print(read_skill_md({self.skill!r}, additional_files=[]))"
                job["skill"] = self.skill
                if not job["steps"]:
                    return f"print(la_chart_read(ticket={token!r}))"
                last = job["steps"][-1]["receipt"]
                require("CHART_OK_" + last in seen, "缺少本次调用回执")
                if len(job["steps"]) == 2:
                    message = job["result"]["answer"] + "\nCHART_DONE_" + last
                    return "final_answer(" + repr(message) + ")"
            if "draft" not in job:
                draft = self.selector(job["records"].copy(), job["question"], job["previous"])
                with self._lock:
                    self._task(token)
                    job["draft"] = draft
            return f"print(la_chart_check(ticket={token!r}))"

    def finish(self, ticket, final):
        """Release a single, checked answer and invalidate its ticket."""
        with self._lock:
            job = self._task(ticket)
            require(tuple(step["name"] for step in job["steps"]) == TOOLS
                    and job.get("skill") == self.skill and "draft" in job, "工具链不完整")
            marker = "CHART_DONE_" + job["steps"][-1]["receipt"]
            answer, sep, tail = final.strip().partition(marker)
            require(sep and not tail.strip() and answer.strip() == job["result"]["answer"],
                    "平台返回文本与已核验的回答不符")
            self._task(ticket)
            self._pending.pop(ticket)
            return job["result"]


def register_chart_tools(mcp, service):
    """Register on an initialized FastMCP-compatible instance."""

    @mcp.tool()
    def la_chart_read(ticket: str) -> dict:
        """读取选中文档的键和快照摘要。正文保留在选文服务中。"""
        return service.step(ticket, TOOLS[0])

    @mcp.tool()
    def la_chart_check(ticket: str) -> dict:
        """对照读取快照核对本次选文，返回引用键和本轮回执。"""
        return service.step(ticket, TOOLS[1])

    return mcp
