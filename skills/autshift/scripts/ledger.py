# SPDX-License-Identifier: Apache-2.0
"""Single-project SQLite ledger. All public mutations run inside write transactions."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from graphlib import TopologicalSorter
import json
import os
from pathlib import Path
import sqlite3
import stat
from threading import get_ident

import planning
import verify


# A database belongs to one project and one coordinating authority.
APPLICATION_ID = 0x41534846  # ASHF
SCHEMA = 1
DISPATCH_SCHEMA = 2  # Opt in on first queue use. Older clients must not race a worker.
TEAM_SCHEMA = 3  # Parallel slots, worktree assignments and integration receipts.
DDL = (
    "CREATE TABLE plans (version INTEGER PRIMARY KEY, body TEXT NOT NULL)",
    """CREATE TABLE attempts (
        id TEXT PRIMARY KEY NOT NULL,
        plan INTEGER NOT NULL REFERENCES plans(version),
        task TEXT NOT NULL, epoch INTEGER NOT NULL, owner TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN
          ('assigned','running','review','verified','failed','interrupted')),
        thread TEXT, turn TEXT, outcome TEXT, verdict TEXT,
        check_seq INTEGER NOT NULL DEFAULT 0,
        stopped INTEGER NOT NULL DEFAULT 0,
        UNIQUE(task, epoch), UNIQUE(thread, turn),
        CHECK ((thread IS NULL) = (turn IS NULL))
    )""",
    """CREATE UNIQUE INDEX one_owner ON attempts(task)
       WHERE state IN ('assigned','running','review')""",
    """CREATE TABLE events (
        seq INTEGER PRIMARY KEY, at TEXT NOT NULL, plan INTEGER NOT NULL,
        action TEXT NOT NULL, attempt TEXT, details TEXT NOT NULL
    )""",
)


class Conflict(Exception):
    """The request conflicts with the current assignment or plan."""


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _connect(path, readonly):
    mode = "ro" if readonly else "rw"
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True,
                         timeout=5, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


class CycleLedger:
    """Keep handles, never transactions, for one thread under the cycle's service lock."""

    def __init__(self, path):
        self.path = path
        self.parent = path.parent
        self._identity = path.lstat()
        self._owner = get_ident()
        self._idle = {}

    def _verify(self):
        if self._owner != get_ident():
            raise Conflict("cycle ledger closed or owned by another thread")
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not info.st_ino or not os.path.samestat(info, self._identity)):
            raise Conflict("cycle ledger changed")

    @contextmanager
    def connection(self, readonly):
        # A control reader can remain open while a separate writer claims a request.
        self._verify()
        db = self._idle.pop(readonly, None) or _connect(self.path, readonly)
        try:
            yield db
        except BaseException:
            db.close()  # Discard and roll back even when COMMIT itself failed.
            raise
        if readonly in self._idle or self._owner is None:
            db.close()
        else:
            self._idle[readonly] = db

    def close(self):
        self._owner = None
        for db in self._idle.values():
            db.close()
        self._idle.clear()


@contextmanager
def session(path: Path | CycleLedger, *, initialize=False, readonly=False):
    """Use a short transaction. Missing or foreign databases are never initialized implicitly."""
    if isinstance(path, CycleLedger):
        if initialize:
            raise Conflict("cannot reinitialize a cycle ledger")
        connection = path.connection(readonly)
    else:
        if initialize:
            # Exclusive creation also protects existing empty files and symlinks.
            with path.open("xb"):
                pass
        elif not path.is_file():
            raise ValueError("expected an initialized ledger file")
        connection = closing(_connect(path, readonly))
    with connection as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
        if initialize:
            for stmt in DDL:
                db.execute(stmt)
            db.execute(f"PRAGMA application_id={APPLICATION_ID}")
            db.execute(f"PRAGMA user_version={SCHEMA}")
        elif (db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
              or db.execute("PRAGMA user_version").fetchone()[0] not in
              (SCHEMA, DISPATCH_SCHEMA, TEAM_SCHEMA)):
            raise ValueError("unknown ledger or unsupported schema version")
        yield Ledger(db)
        if isinstance(path, CycleLedger):
            path._verify()
        db.commit()


class Ledger:
    def __init__(self, db):
        self.db = db
        row = db.execute("SELECT body FROM plans ORDER BY version DESC LIMIT 1").fetchone()
        self.plan = json.loads(row[0]) if row else None

    @property
    def version(self):
        return self.plan["plan"]

    def log(self, action, attempt=None, **details):
        event = self.db.execute(
            "INSERT INTO events(at,plan,action,attempt,details) VALUES (?,?,?,?,?)",
            (datetime.now(timezone.utc).isoformat(), self.version, action, attempt, encode(details)),
        )
        return event.lastrowid

    def history(self, after, limit):
        if not 0 <= after <= 2**63 - 1 or not 1 <= limit <= 500:
            raise ValueError("expected a nonnegative cursor and a limit of 1..500")
        rows = self.db.execute("SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?",
                               (after, limit))
        return {"events": [dict(row) | {"details": json.loads(row["details"])} for row in rows]}

    def apply(self, plan, previous=None):
        planning.validate_plan(plan)
        if self.plan:
            if previous != self.version or plan["plan"] <= self.version:
                raise Conflict("stale plan version")
            if self.db.execute(
                "SELECT 1 FROM attempts WHERE state!='verified' AND stopped=0 LIMIT 1"
            ).fetchone():
                raise Conflict("reconcile or explicitly stop outstanding attempts before revising")
        elif previous is not None:
            raise Conflict("missing prior plan")
        self.plan = plan
        self.db.execute("INSERT INTO plans VALUES (?,?)", (self.version, encode(plan)))
        self.log("init" if previous is None else "revise", previous=previous, goal=plan["goal"])
        return {"plan": self.version, "goal": plan["goal"], "count": len(plan["tasks"])}

    def tasks(self):
        return {task["id"]: task for task in self.plan["tasks"]}

    def read_plan(self, version=None):
        if version is None:
            return self.plan
        row = self.db.execute("SELECT body FROM plans WHERE version=?", (version,)).fetchone()
        if row is None:
            raise Conflict("unknown plan version")
        return json.loads(row["body"])

    def latest(self):
        rows = self.db.execute(
            """SELECT * FROM attempts WHERE plan=? AND (task,epoch) IN
               (SELECT task,MAX(epoch) FROM attempts WHERE plan=? GROUP BY task)""",
            (self.version, self.version))
        return {row["task"]: row for row in rows}

    def current(self, attempt):
        row = self.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
        if row is None or row["plan"] != self.version or self.db.execute(
            "SELECT 1 FROM attempts WHERE task=? AND epoch>?", (row["task"], row["epoch"])
        ).fetchone():
            raise Conflict("unknown or superseded attempt")
        return row

    def assignment(self, row):
        return {"v": 1, "task": row["task"], "plan": row["plan"], "attempt": row["id"],
                "epoch": row["epoch"], "required": self.tasks()[row["task"]]["required"]}

    def describe(self, row):
        return {"assignment": self.assignment(row), "state": row["state"],
                "owner": row["owner"], "thread": row["thread"], "turn": row["turn"],
                "needs_reconciliation": self.unsettled(row)}

    @staticmethod
    def unsettled(row):
        return row["state"] in ("failed", "interrupted") and not row["stopped"]

    def states(self, latest, candidate):
        """Project accepted records onto one independently observed build, including ancestors."""
        states = {}
        graph = {task["id"]: task["depends_on"] for task in self.plan["tasks"]}
        for task in TopologicalSorter(graph).static_order():
            row = latest.get(task)
            state = row["state"] if row else "open"
            if state == "verified":
                verdict = json.loads(row["verdict"])
                if (verdict["candidate"] != candidate
                        or any(states[key] != "verified" for key in graph[task])):
                    state = "review"
            states[task] = state
        return states

    def show(self, candidate, snapshot):
        latest = self.latest()
        states = self.states(latest, candidate)
        eligible = states.copy()
        work = []
        for task in self.plan["tasks"]:
            key = task["id"]
            row = latest.get(key)
            item = {"task": key, "state": states[key],
                    "waiting_on": [d for d in task["depends_on"] if states[d] != "verified"]}
            if row:
                item.update(attempt=row["id"], owner=row["owner"], epoch=row["epoch"],
                            needs_reconciliation=self.unsettled(row),
                            recorded_state=row["state"], thread=row["thread"], turn=row["turn"])
                if self.unsettled(row):
                    eligible[key] = "review"
                if row["verdict"]:
                    verdict = json.loads(row["verdict"])
                    item["last_check"] = {k: verdict[k] for k in ("candidate", "status", "issues")}
                    item["last_check"]["seq"] = row["check_seq"]
            work.append(item)
        goal = self.plan["goal"]
        return {"plan": self.version, "goal": goal, "candidate": candidate,
                "goal_verified": states[goal] == "verified" if candidate else None,
                "tasks": work, "recommendations": planning.recommend(self.plan, eligible, snapshot),
                "cursor": self.db.execute("SELECT MAX(seq) FROM events").fetchone()[0]}

    def check_dependencies(self, task, candidate):
        deps = self.tasks()[task]["depends_on"]
        if deps and not candidate:
            raise Conflict("a candidate is required to confirm prerequisites")
        if deps:
            states = self.states(self.latest(), candidate)
            if any(states[d] != "verified" for d in deps):
                raise Conflict("unverified prerequisites for this candidate")

    def assign(self, task, owner, attempt, previous=None):
        verify.identifier(owner, "owner")
        verify.identifier(attempt, "attempt")
        epoch = self.db.execute("SELECT COALESCE(MAX(epoch),0)+1 FROM attempts WHERE task=?",
                                (task,)).fetchone()[0]
        try:
            self.db.execute(
                "INSERT INTO attempts(id,plan,task,epoch,owner,state) VALUES (?,?,?,?,?,'assigned')",
                (attempt, self.version, task, epoch, owner))
        except sqlite3.IntegrityError:
            raise Conflict("attempt ID already used or task already assigned") from None
        self.log("handoff" if previous else "claim", attempt, task=task, owner=owner,
                 epoch=epoch, previous=previous)
        return self.describe(self.current(attempt))

    def claim(self, task, version, owner, attempt, candidate):
        if version != self.version or task not in self.tasks():
            raise Conflict("unknown task or stale plan")
        latest = self.latest().get(task)
        if latest and not latest["stopped"]:
            raise Conflict("task has a live or completed attempt; reconcile it first")
        self.check_dependencies(task, candidate)
        return self.assign(task, owner, attempt)

    def check_manual(self, attempt):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= DISPATCH_SCHEMA:
            if self.db.execute(
                """SELECT 1 FROM dispatch_jobs WHERE attempt=? AND
                   state IN ('queued','starting','running','uncertain')""", (attempt,)
            ).fetchone():
                raise Conflict("dispatcher owns this attempt; interrupt or recover it first")
            edit = self.edit(attempt)
            if edit and edit["stage"] == "integrating":
                raise Conflict("finish or reconcile the integration first")

    def edit(self, attempt):
        if self.db.execute("PRAGMA user_version").fetchone()[0] == TEAM_SCHEMA:
            return self.db.execute("SELECT * FROM edits WHERE attempt=?", (attempt,)).fetchone()
        return None

    def start(self, attempt, thread=None, turn=None, *, dispatched=False):
        if not dispatched:
            self.check_manual(attempt)
        row = self.current(attempt)
        if (thread is None) != (turn is None):
            raise ValueError("provide both thread and turn, or neither")
        if thread is not None:
            verify.identifier(thread, "thread")
            verify.identifier(turn, "turn")
            if (not dispatched
                    and self.db.execute("PRAGMA user_version").fetchone()[0] >= DISPATCH_SCHEMA
                    and self.db.execute("SELECT 1 FROM dispatch_jobs WHERE thread=?", (thread,)).fetchone()):
                raise Conflict("chat belongs to the dispatcher")
        if row["state"] == "running" and (thread, turn) == (row["thread"], row["turn"]):
            return self.describe(row)
        if row["state"] != "assigned":
            raise Conflict("expected an assigned attempt")
        try:
            self.db.execute("UPDATE attempts SET state='running',thread=?,turn=? WHERE id=?",
                            (thread, turn, attempt))
        except sqlite3.IntegrityError:
            raise Conflict("Codex turn already bound") from None
        self.log("start", attempt, thread=thread, turn=turn)
        return self.describe(self.current(attempt))

    def finish(self, attempt, outcome, thread=None, turn=None, *, dispatched=False):
        if not dispatched:
            self.check_manual(attempt)
        row = self.current(attempt)
        if (row["thread"], row["turn"]) != (thread, turn):
            raise Conflict("expected the bound source for this attempt")
        if outcome not in ("completed", "failed", "interrupted"):
            raise ValueError("unrecognized terminal outcome")
        if row["outcome"] == outcome:
            return self.describe(row) | {"duplicate": True}
        if row["state"] != "running":
            raise Conflict("attempt no longer running")
        state = "review" if outcome == "completed" else outcome
        self.db.execute("UPDATE attempts SET state=?,outcome=? WHERE id=?", (state, outcome, attempt))
        self.log("finish", attempt, outcome=outcome)
        return self.describe(self.current(attempt)) | {"duplicate": False}

    def stop(self, attempt):
        """Caller has confirmed that the writer stopped. No OS signal is sent."""
        self.check_manual(attempt)
        row = self.current(attempt)
        if row["state"] == "verified" or row["stopped"]:
            raise Conflict("only outstanding work may be stopped")
        self.db.execute("""UPDATE attempts SET stopped=1,
                           state=CASE WHEN state='failed' THEN state ELSE 'interrupted' END
                           WHERE id=?""", (attempt,))
        self.log("stop", attempt, prior=row["state"])
        return self.describe(self.current(attempt))

    def handoff(self, previous, owner, attempt, candidate):
        row = self.current(previous)
        self.check_dependencies(row["task"], candidate)
        self.stop(previous)
        return self.assign(row["task"], owner, attempt, previous)

    def integration_commit(self, attempt):
        edit = self.edit(attempt)
        if edit:
            receipt = self.db.execute(
                "SELECT candidate,checks FROM integrations WHERE branch=? AND stage='integrated'",
                (edit["integration"],)).fetchone()
            if (edit["stage"] != "integrated" or not receipt or not receipt["candidate"]
                    or not receipt["checks"] or not json.loads(receipt["checks"])["passed"]):
                raise Conflict("integrate and retest this edit before acceptance")
            return receipt["candidate"]
        return None

    def accept(self, attempt, candidate, report, evidence, after_check=0, *, proven_ancestor=None):
        row = self.current(attempt)
        integrated = self.integration_commit(attempt)
        if integrated and integrated != candidate and integrated != proven_ancestor:
            raise Conflict("accept the integration commit or verify a descendant with --git")
        if row["state"] not in ("review", "verified") or row["outcome"] != "completed":
            raise Conflict("only completed work can be verified")
        self.check_dependencies(row["task"], candidate)
        verdict = verify.verify(self.assignment(row), report, evidence, candidate)
        if "report_mismatch" in verdict["reasons"]:
            raise Conflict("report belongs to a different assignment or candidate")
        state = "verified" if verdict["status"] == "verified" else "review"
        verdict["references"] = {c["criterion"]: c["evidence"] for c in report["checks"]}
        encoded = encode(verdict)
        if encoded == row["verdict"]:
            return verdict | {"check_seq": row["check_seq"], "duplicate": True}
        if after_check != row["check_seq"]:
            raise Conflict("stale check; inspect show and supply the latest --after-check")
        # A newer file cannot erase an observed failure for the current attempt.
        if row["verdict"] and "failed" in json.loads(row["verdict"])["reasons"]:
            raise Conflict("confirmed failure; hand off to a fresh attempt after reconciliation")
        seq = self.log("check", attempt, candidate=candidate, status=verdict["status"],
                       issues=verdict["issues"], references=verdict["references"])
        self.db.execute("UPDATE attempts SET state=?,verdict=?,check_seq=? WHERE id=?",
                        (state, encoded, seq, attempt))
        return verdict | {"check_seq": seq, "duplicate": False}
