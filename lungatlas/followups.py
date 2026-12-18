"""Resolve a prior reference or ask a doctor to choose a specific authorized row.

The host supplies the current chart, grant, permitted keys and previous reference
on each read. No browser or model may supply these values. The public example
uses only synthetic documents. These handlers do not call an LLM.
"""

from contextlib import closing
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
import re
import secrets
import sqlite3
import threading
import time

from .answers import visit_plan
from .server import digest


class Decisions:
    """An aggregate only. Never store document keys, identities, queries or tickets."""

    EVENTS = ("direct", "clarify", "confirmed", "blocked", "invalidated")

    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS decisions(
                event TEXT PRIMARY KEY CHECK(event IN
                    ('direct','clarify','confirmed','blocked','invalidated')),
                count INTEGER NOT NULL CHECK(count > 0))"""
            )

    def add(self, event):
        if event not in self.EVENTS:
            raise ValueError("Unknown decision")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                """INSERT INTO decisions VALUES (?,1) ON CONFLICT(event)
                          DO UPDATE SET count=count+1""",
                (event,),
            )

    def totals(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute("SELECT event,count FROM decisions ORDER BY event"))


@dataclass(frozen=True)
class ChartView:
    """grant is the fresh result of Grants.current, or None on revocation."""

    chart: dict
    allowed: frozenset[str]
    previous: str
    grant: dict | None


@dataclass(frozen=True)
class Pending:
    ticket: str
    stamp: str
    positions: tuple[int, ...]
    deadline: float


def _choice(position, row):
    """Position is 1-based in the doctor's authorized order, not the database."""
    try:
        day = date.fromisoformat(row.get("day", "")).isoformat()
    except (ValueError, TypeError):
        day = ""
    hm = row.get("time")
    if not isinstance(hm, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", hm):
        hm = ""
    return {"position": position, "day": day, "time": hm, "kind": row["kind"]}


class Followups:
    """One outstanding selection per session, held in the owning process for 90s."""

    def __init__(self, doctor, open_chart, counters, *, clock=time.monotonic):
        if doctor.role != "doctor":
            raise ValueError("Doctor role required")
        self.doctor = doctor
        self.open_chart = open_chart
        self.counters = counters
        self.clock = clock
        self.pending = {}
        self.lock = threading.Lock()

    def _load(self, token):
        if not self.doctor.valid(token):
            raise PermissionError
        current = self.open_chart(token)
        if not current or not current.grant or not current.grant.get("revision"):
            raise PermissionError
        if current.grant["pid"] != current.chart["patient_id"]:
            raise PermissionError
        rows = [deepcopy(r) for r in current.chart["records"] if r["key"] in current.allowed]
        stamp = digest([current.grant, sorted(current.allowed), current.previous, rows])
        return current, rows, stamp

    def _fresh(self, token, stamp):
        if self._load(token)[2] != stamp:
            raise PermissionError

    def _prune(self):
        now = self.clock()
        self.pending = {k: v for k, v in self.pending.items() if v.deadline > now}

    def _answer(self, token, stamp, row, status, deadline=None):
        # The selected row is returned verbatim; no generative rewrite is involved.
        answer = row["day"] + " · " + row["title"] + "\n" + row["body"]
        self._fresh(token, stamp)
        if deadline is not None and self.clock() >= deadline:
            raise PermissionError
        self.counters.add(status)
        return {"status": status, "answer": answer}

    def ask(self, token, question):
        owner = digest(token)
        with self.lock:
            self._prune()
            self.pending.pop(owner, None)
        view, rows, stamp = self._load(token)
        visible = {**view.chart, "records": rows}
        status, keys = visit_plan(visible, question, view.allowed, view.previous)
        if status == "blocked":
            self.counters.add("blocked")
            return {"status": status}
        wanted = set(keys)
        positions = tuple(i for i, r in enumerate(rows, 1) if r["key"] in wanted)
        if status == "direct":
            return self._answer(token, stamp, rows[positions[0] - 1], status)
        choices = [_choice(i, rows[i - 1]) for i in positions]
        self._fresh(token, stamp)
        with self.lock:
            item = Pending(secrets.token_urlsafe(24), stamp, positions, self.clock() + 90)
            self.pending[owner] = item
        self.counters.add("clarify")
        return {"status": status, "ticket": item.ticket, "choices": choices}

    def confirm(self, token, ticket, number):
        """A single-use ordinal, bound to session, grant, reference, scope and ordered snapshot."""
        owner = digest(token)
        try:
            with self.lock:
                self._prune()
                item = self.pending.get(owner)
                if (
                    not item
                    or not isinstance(ticket, str)
                    or not ticket.isascii()
                    or not secrets.compare_digest(ticket, item.ticket)
                ):
                    raise PermissionError
                del self.pending[owner]
            if type(number) is not int or not 1 <= number <= len(item.positions):
                raise PermissionError
            _, rows, stamp = self._load(token)
            if stamp != item.stamp or self.clock() >= item.deadline:
                raise PermissionError
            return self._answer(
                token, stamp, rows[item.positions[number - 1] - 1], "confirmed", item.deadline
            )
        except PermissionError:
            self.counters.add("invalidated")
            raise


def install_followups(app, service):
    """Install behind Gate.install on a private doctor app with host origin checks."""
    from fastapi import Request, Response

    @app.post("/followups")
    def ask(request: Request, body: dict):
        question = body.get("question")
        if (
            set(body) != {"question"}
            or not isinstance(question, str)
            or not 0 < len(question.strip()) <= 500
        ):
            return Response(status_code=400)
        try:
            return service.ask(request.state.role_token, question)
        except PermissionError:
            return Response(status_code=403)

    @app.post("/followups/confirm")
    def confirm(request: Request, body: dict):
        if set(body) != {"ticket", "number"}:
            return Response(status_code=400)
        try:
            return service.confirm(request.state.role_token, body["ticket"], body["number"])
        except PermissionError:
            return Response(status_code=409)

    return app
