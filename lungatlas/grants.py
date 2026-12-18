"""Short-lived one-time chart passes. Use a fresh demo database, never patient data."""
import base64
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


def digest(text):
    return hashlib.sha256(text.encode("utf8")).hexdigest()


def verify(ok):
    if not ok:
        raise PermissionError("凭证失效")


class Grants:
    """Serialize issuance, redemption and withdrawal using BEGIN IMMEDIATE."""

    def __init__(self, database, admin, doctor, *, clock=time.time):
        if admin.role != "admin" or doctor.role != "doctor":
            raise ValueError("Incorrect role binding")
        self.path = Path(database)
        self.admin = admin
        self.doctor = doctor
        self.clock = clock
        with self._connection(write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS passes(
                pid TEXT PRIMARY KEY, revision TEXT UNIQUE NOT NULL, archive TEXT NOT NULL,
                proof TEXT UNIQUE, owner TEXT UNIQUE, handle TEXT UNIQUE, expires INTEGER NOT NULL,
                epoch TEXT NOT NULL, issuer TEXT NOT NULL)""")

    @contextmanager
    def _connection(self, write=False):
        target = self.path if write else self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(target, uri=not write, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def change(self, pid, archive, revision, action, token):
        """Issue or revoke only against the last observed revision."""
        verify(self.admin.valid(token))
        rid = secrets.token_hex(14)
        with self._connection(write=True) as db:
            old = db.execute("SELECT revision FROM passes WHERE pid=?", (pid,)).fetchone()
            if revision != (old[0] if old else ""):
                raise ValueError("凭证状态已更改")
            if action == "issue":
                epoch = self.doctor.policy.epoch("doctor")
                verify(epoch)
                raw = base64.b32encode(secrets.token_bytes(15)).decode("ascii")
                expiry = int(self.clock()) + 1800
                db.execute("INSERT OR REPLACE INTO passes VALUES (?,?,?,?,null,null,?,?,?)",
                           (pid, rid, archive, digest(raw), expiry, epoch, digest(token)))
                result = dict(status="issued", revision=rid, expires=expiry,
                              code="-".join(raw[i:i + 6] for i in range(0, len(raw), 6)))
            else:
                if not old or action != "revoke":
                    raise ValueError("未找到可撤销的凭证")
                db.execute("UPDATE passes SET proof=null,owner=null,handle=null,revision=? WHERE pid=?",
                           (rid, pid))
                result = dict(status="closed", revision=rid, expires=0)
            verify(self.admin.valid(token))
        return result

    def redeem(self, code, archive, token, allowed):
        verify(self.doctor.valid(token))
        verify(isinstance(code, str) and 1 <= len(code) <= 80)
        raw = re.sub(r"[\s-]", "", code).upper()
        verify(re.fullmatch(r"[A-Z2-7]{24}", raw))
        owner = digest(token)
        with self._connection(write=True) as db:
            row = db.execute(
                "SELECT * FROM passes WHERE proof=? AND archive=? AND expires>? AND epoch=?",
                (digest(raw), archive, self.clock(), self.doctor.policy.epoch("doctor")),
            ).fetchone()
            verify(row and row["pid"] in allowed())
            handle = secrets.token_urlsafe(24)
            # A doctor can have only one open chart per session.
            db.execute("UPDATE passes SET owner=null,handle=null WHERE owner=?", (owner,))
            db.execute("UPDATE passes SET proof=null,owner=?,handle=? WHERE pid=?",
                       (owner, digest(handle), row["pid"]))
            verify(self.doctor.valid(token))
        return row["pid"], handle

    def current(self, token, archive, allowed, handle, revision):
        if not self.doctor.valid(token) or not handle:
            return None
        with self._connection() as db:
            row = db.execute(
                "SELECT pid,handle,revision,expires FROM passes "
                "WHERE owner=? AND archive=? AND expires>? AND epoch=?",
                (digest(token), archive, self.clock(), self.doctor.policy.epoch("doctor")),
            ).fetchone()
        if not row or not secrets.compare_digest(digest(handle), row["handle"]):
            return None
        if revision != row["revision"] or row["pid"] not in allowed():
            return None
        return dict(pid=row["pid"], revision=row["revision"], expires=row["expires"])

    def close(self, token, handle):
        with self._connection(write=True) as db:
            result = db.execute("UPDATE passes SET owner=null,handle=null WHERE owner=? AND handle=?",
                                (digest(token), digest(handle)))
            return result.rowcount == 1
