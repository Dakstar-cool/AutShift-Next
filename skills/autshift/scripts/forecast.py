# SPDX-License-Identifier: Apache-2.0
"""Operation times from this project's ledger only. No global model or cache."""

from collections import defaultdict
from datetime import datetime, timezone
import json
from statistics import median, quantiles

import build_profiles


WINDOW = 31
_CHATS = ("edit", "review")
_CHECKS = ("test", "build-test")


def setup(store):
    """Keep ledger v3 compatible. Old operations remain observations, never backfilled forecasts."""
    store.db.execute("""CREATE TABLE IF NOT EXISTS dispatch_forecasts (
        operation INTEGER PRIMARY KEY REFERENCES dispatch_operations(id),
        estimate_seconds REAL, samples INTEGER NOT NULL, basis TEXT NOT NULL,
        low_seconds REAL, high_seconds REAL, actual_seconds REAL, absolute_error_seconds REAL,
        phase TEXT CHECK(phase IN ('development','repair'))
    )""")
    if "phase" not in _columns(store):
        # A NULL phase on a saved edit identifies an original, pooled prediction.
        store.db.execute("""ALTER TABLE dispatch_forecasts ADD COLUMN phase TEXT
                           CHECK(phase IN ('development','repair'))""")
    store.db.execute("""CREATE INDEX IF NOT EXISTS operations_by_completion
                       ON dispatch_operations(ended DESC,id DESC) WHERE ended IS NOT NULL""")
    store.db.execute("""CREATE INDEX IF NOT EXISTS operations_by_attempt
                       ON dispatch_operations(attempt,id)""")


def _columns(store):
    return {r["name"] for r in store.db.execute("PRAGMA table_info(dispatch_forecasts)")}


def _exists(store, table):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone() is not None


def phase_sql(store):
    """Resolve an edit's phase in a query with dispatch_jobs j and optional edits e."""
    if not _exists(store, "edits"):
        return "NULL"
    conditions = []
    if _exists(store, "edit_repairs"):
        conditions.append("""EXISTS (SELECT 1 FROM edit_repairs r
                              WHERE r.attempt=j.attempt AND r.generation>0)""")
    if _exists(store, "edit_phases"):
        conditions.append("""EXISTS (SELECT 1 FROM edit_phases p
                              WHERE p.attempt=j.attempt AND p.phase='repair')""")
    repair = " OR ".join(conditions) or "0"
    return f"CASE WHEN e.attempt IS NULL THEN NULL WHEN {repair} THEN 'repair' ELSE 'development' END"


def phase_for(store, attempt):
    """Look up one edit. Queue scans use the indexed expression directly."""
    phase = phase_sql(store)
    if phase == "NULL":
        return None
    row = store.db.execute(f"""SELECT {phase} FROM dispatch_jobs j
                               JOIN edits e ON e.attempt=j.attempt WHERE j.attempt=?""", (attempt,)).fetchone()
    return row[0] if row else None


def _elapsed(started, ended):
    try:
        start, end = datetime.fromisoformat(started), datetime.fromisoformat(ended)
        if start.utcoffset() is not None and end.utcoffset() is not None and end > start:
            return (end - start).total_seconds()
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _profiles(tests):
    try:
        specs = json.loads(tests)
        if isinstance(specs, list) and 1 <= len(specs) <= 16:
            return tuple(sorted(build_profiles.parse(spec).kind for spec in specs))
    except (ValueError, TypeError, RecursionError):
        pass
    return ("unknown",)


def signature(kind, model, tests=None, *, phase=None):
    """Test profile multiplicity matters. Never include selectors, paths or prompts."""
    if kind in _CHECKS:
        return kind, None, _profiles(tests), None
    if kind in _CHATS:
        return kind, model, (), (phase or "development") if kind == "edit" else None
    return "unknown", None, (), None


def check_kind(profiles):
    return "build-test" if set(profiles) & {"ctest", "gradle", "cargo", "go"} else "test"


def _estimate(history, key):
    values = history.get(key, [])
    kind, model, _, phase = key
    basis = "kind_profiles" if kind in _CHECKS else "kind_model" if model else "kind"
    if phase:
        basis = "kind_phase_model" if model else "kind_phase"
    low = high = None
    if len(values) >= 2:
        # Empirical middle half of past durations, not a confidence guarantee.
        low, _, high = quantiles(values, n=4, method="inclusive")
        low, high = round(low, 6), round(high, 6)
    return dict(phase=phase, legacy_mixed=False, estimate_seconds=round(median(values), 6) if values else None,
                samples=len(values), basis=basis if values else "cold_start",
                low_seconds=low, high_seconds=high, actual_seconds=None, absolute_error_seconds=None)


def _archive(store, wanted=None):
    """Stream newest first. Resolve old phases in SQL without loading prompts or answers."""
    if not _exists(store, "dispatch_operations"):
        return
    columns = _columns(store)
    tests, joins = "NULL", ""
    if _exists(store, "edits"):
        tests = "e.tests"
        joins = "LEFT JOIN edits e ON e.attempt=o.attempt"
    phase = phase_sql(store)
    metrics = "NULL AS basis,NULL AS estimate_seconds,NULL AS absolute_error_seconds"
    if columns:
        joins += " LEFT JOIN dispatch_forecasts f ON f.operation=o.id"
        metrics = "f.basis,f.estimate_seconds,f.absolute_error_seconds"
        if "phase" in columns:
            phase = f"COALESCE(f.phase,{phase})"
    recorded_phase = "f.phase" if "phase" in columns else "NULL"
    fields = f"{metrics},{recorded_phase} AS recorded_phase" if wanted is None else "NULL"
    where, params = "", []
    if wanted is not None:
        kinds = {key[0] for key in wanted}
        where = f"""WHERE o.ended IS NOT NULL AND o.kind IN ({','.join('?' for _ in kinds)}) AND
            ((o.kind IN ('edit','review') AND o.state='completed') OR
             (o.kind IN ('test','build-test') AND o.state='passed'))"""
        params.extend(kinds)
        phases = {key[3] for key in wanted}
        if kinds == {"edit"} and len(phases) == 1:
            where += f" AND ({phase})=?"
            params.extend(phases)
        models = {key[1] for key in wanted}
        if None not in models and len(models) <= 64:
            where += f" AND j.model IN ({','.join('?' for _ in models)})"
            params.extend(models)
    yield from store.db.execute(f"""SELECT o.kind,o.state,o.started,o.ended,j.model,{tests} AS tests,
            CASE WHEN o.kind='edit' THEN {phase} END AS phase,{fields}
        FROM dispatch_operations o JOIN dispatch_jobs j ON j.attempt=o.attempt {joins}
        {where} ORDER BY o.ended DESC,o.id DESC""", params)


def _learn(history, row, key, cutoff, wanted=None):
    kind, model, profiles, phase = key
    expected = "completed" if kind in _CHATS else "passed"
    if row["state"] != expected or profiles == ("unknown",) or kind == "unknown":
        return
    # The catalog resolves the default model only after admission. The broader
    # bucket can combine models of the same kind, never different edit phases.
    buckets = (key, (kind, None, (), phase)) if model else (key,)
    eligible = [b for b in buckets if (wanted is None or b in wanted) and len(history[b]) < WINDOW]
    if not eligible:
        return
    seconds = _elapsed(row["started"], row["ended"])
    if seconds is None or datetime.fromisoformat(row["ended"]) > cutoff:
        return
    for bucket in eligible:
        history[bucket].append(seconds)
        if wanted is not None and len(history[bucket]) == WINDOW:
            wanted.remove(bucket)


def _history(store, cutoff, wanted):
    """Only finished successes visible at admission can influence a prediction."""
    history = defaultdict(list)
    for row in _archive(store, wanted):
        key = signature(row["kind"], row["model"], row["tests"], phase=row["phase"])
        _learn(history, row, key, cutoff, wanted)
        if not wanted:
            break
    return history


def predict(store, keys, started):
    if not keys:
        return {}
    unique = set(keys.values())
    history = _history(store, datetime.fromisoformat(started), unique.copy())
    estimates = {key: _estimate(history, key) for key in unique}
    return {attempt: estimates[key].copy() for attempt, key in keys.items()}


def record(store, operation, prediction):
    """Called in the same transaction as the reservation, before any worker starts."""
    store.db.execute("""INSERT INTO dispatch_forecasts
        (operation,estimate_seconds,samples,basis,low_seconds,high_seconds,phase)
        VALUES(:operation,:estimate_seconds,:samples,:basis,:low_seconds,:high_seconds,:phase)""",
        dict(prediction, operation=operation))


def _with_phase(data, phase):
    # Old forecasts are immutable evidence. Never re-score a pooled forecast
    # as if its estimate had used only observations from the current phase.
    mixed = phase is not None and not data.get("phase") and data["basis"] != "unrecorded"
    return dict(data, phase=data.get("phase") or phase, legacy_mixed=data.get("legacy_mixed", mixed))


def annotate_decision(decision, phase):
    """Enrich a decoded legacy decision in memory without rewriting history."""
    if decision:
        decision["phase"] = phase if decision.get("kind") == "edit" else None
        if decision.get("forecast"):
            decision["forecast"] = _with_phase(decision["forecast"], decision["phase"])
            decision["phase"] = decision["forecast"]["phase"]
    return decision


def finish(store, operation, ended):
    if not _exists(store, "dispatch_forecasts"):
        return None
    row = store.db.execute("SELECT * FROM dispatch_forecasts WHERE operation=?",
                           (operation["id"],)).fetchone()
    if not row:
        return None
    actual = _elapsed(operation["started"], ended)
    estimate = row["estimate_seconds"]
    error = round(abs(actual - estimate), 6) if actual is not None and estimate is not None else None
    store.db.execute("""UPDATE dispatch_forecasts SET actual_seconds=?,absolute_error_seconds=?
                        WHERE operation=?""", (actual, error, operation["id"]))
    data = dict(row)
    del data["operation"]
    phase = data.get("phase")
    if operation["kind"] == "edit" and not phase:
        phase = phase_for(store, operation["attempt"])
    return _with_phase(dict(data, actual_seconds=actual, absolute_error_seconds=error), phase)


def annotate(store, attempt, operations, decision=None):
    saved = {}
    if operations and _exists(store, "dispatch_forecasts"):
        for row in store.db.execute("""SELECT f.* FROM dispatch_operations o
                JOIN dispatch_forecasts f ON f.operation=o.id WHERE o.attempt=?""", (attempt,)):
            data = dict(row)
            saved[data.pop("operation")] = data
    has_edit = any(op["kind"] == "edit" for op in operations) or (decision and decision.get("kind") == "edit")
    phase = phase_for(store, attempt) if has_edit else None
    for row in operations:
        item = saved.get(row["id"])
        if item is None:
            item = dict(estimate_seconds=None, samples=0, basis="unrecorded", low_seconds=None,
                        high_seconds=None, actual_seconds=_elapsed(row["started"], row["ended"]),
                        absolute_error_seconds=None)
        row["forecast"] = _with_phase(item, phase if row["kind"] == "edit" else None)
        row["phase"] = row["forecast"]["phase"]
    annotate_decision(decision, phase)


class _Scores:
    def __init__(self):
        self.recorded = self.estimated = 0
        self.errors = []

    def add(self, row):
        self.recorded += 1
        self.estimated += row["estimate_seconds"] is not None
        if row["absolute_error_seconds"] is not None:
            self.errors.append(row["absolute_error_seconds"])

    def report(self):
        errors = self.errors
        return dict(recorded=self.recorded, estimated=self.estimated, scored=len(errors),
                    coverage=round(self.estimated / self.recorded, 6) if self.recorded else None,
                    mae_seconds=round(sum(errors) / len(errors), 6) if errors else None,
                    median_absolute_error_seconds=round(median(errors), 6) if errors else None)


class _Summary:
    def __init__(self):
        self.operations = self.completed = self.successful = 0
        self.current, self.mixed = _Scores(), _Scores()

    def add(self, row):
        self.operations += 1
        self.completed += row["state"] != "running"
        self.successful += row["state"] in ("completed", "passed")
        # Count all monitored starts, including cold starts. Never backfill
        # estimates or error statistics for observations made before forecasting.
        if row["basis"] is not None:
            mixed = row["kind"] == "edit" and row["recorded_phase"] is None
            (self.mixed if mixed else self.current).add(row)

    def report(self):
        return dict(operations=self.operations, completed=self.completed, successful=self.successful,
                    legacy_mixed=self.mixed.report(), **self.current.report())


def _labels(key):
    kind, model, profiles, phase = key
    return {"kind": kind, "model": model, "profiles": list(profiles), "phase": phase}


def report(store):
    """Compute estimates and actual scores together in one read-only operation scan."""
    history = defaultdict(list)
    total, groups = _Summary(), defaultdict(_Summary)
    now = datetime.now(timezone.utc)
    for row in _archive(store):
        key = signature(row["kind"], row["model"], row["tests"], phase=row["phase"])
        total.add(row)
        groups[key].add(row)
        _learn(history, row, key, now)
    queued = []
    if _exists(store, "dispatch_jobs"):
        tests = "e.tests" if _exists(store, "edits") else "NULL"
        join = "LEFT JOIN edits e ON e.attempt=j.attempt" if tests != "NULL" else ""
        waiting = " OR (j.state='running' AND e.stage='waiting')" if join else ""
        for row in store.db.execute(f"""SELECT j.attempt,j.model,j.state,{tests} AS tests,
                {phase_sql(store)} AS phase FROM dispatch_jobs j {join}
                WHERE j.state='queued' {waiting} ORDER BY j.seq"""):
            kind = "edit" if row["tests"] is not None else "review"
            if row["state"] == "running":
                kind = check_kind(_profiles(row["tests"]))
            key = signature(kind, row["model"], row["tests"], phase=row["phase"])
            queued.append(dict(_labels(key), attempt=row["attempt"], forecast=_estimate(history, key)))
    return dict(total.report(), groups=[
        _labels(key) | summary.report() | {"next": _estimate(history, key)}
        for key, summary in groups.items()
    ], queued=queued)
