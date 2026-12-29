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
        low_seconds REAL, high_seconds REAL, actual_seconds REAL, absolute_error_seconds REAL
    )""")
    store.db.execute("""CREATE INDEX IF NOT EXISTS operations_by_completion
                       ON dispatch_operations(ended DESC,id DESC) WHERE ended IS NOT NULL""")


def _exists(store, table):
    return store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (table,)).fetchone() is not None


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


def signature(kind, model, tests=None):
    """Test profile multiplicity matters. Never include selectors, paths or prompts."""
    if kind in _CHECKS:
        return kind, None, _profiles(tests)
    if kind in _CHATS:
        return kind, model, ()
    return "unknown", None, ()


def check_kind(profiles):
    return "build-test" if set(profiles) & {"ctest", "gradle", "cargo", "go"} else "test"


def _estimate(history, key):
    values = history.get(key, [])
    kind, model, _ = key
    basis = "kind_profiles" if kind in _CHECKS else "kind_model" if model else "kind"
    low = high = None
    if len(values) >= 2:
        # Empirical middle half of past durations, not a confidence guarantee.
        low, _, high = quantiles(values, n=4, method="inclusive")
        low, high = round(low, 6), round(high, 6)
    return dict(estimate_seconds=round(median(values), 6) if values else None,
                samples=len(values), basis=basis if values else "cold_start",
                low_seconds=low, high_seconds=high, actual_seconds=None, absolute_error_seconds=None)


def _history(store, cutoff, wanted=None):
    """Only finished successes visible at admission can influence a prediction."""
    history = defaultdict(list)
    if not _exists(store, "dispatch_operations"):
        return history
    tests = "e.tests" if _exists(store, "edits") else "NULL"
    join = "LEFT JOIN edits e ON e.attempt=o.attempt" if tests != "NULL" else ""
    kinds = {key[0] for key in wanted} if wanted else set()
    where = f"AND o.kind IN ({','.join('?' for _ in kinds)})" if kinds else ""
    rows = store.db.execute(f"""SELECT o.kind,o.started,o.ended,j.model,{tests} AS tests
        FROM dispatch_operations o JOIN dispatch_jobs j ON j.attempt=o.attempt {join}
        WHERE o.ended IS NOT NULL {where} AND
          ((o.kind IN ('edit','review') AND o.state='completed') OR
           (o.kind IN ('test','build-test') AND o.state='passed'))
        ORDER BY o.ended DESC,o.id DESC""", tuple(kinds))
    for row in rows:
        seconds = _elapsed(row["started"], row["ended"])
        if seconds is None or datetime.fromisoformat(row["ended"]) > cutoff:
            continue
        key = signature(row["kind"], row["model"], row["tests"])
        kind, model, profiles = key
        if profiles == ("unknown",):
            continue
        # The catalog resolves the default model only after admission. In this
        # case use all recent turns of this kind, without guessing a model.
        buckets = (key, (kind, None, ())) if model else (key,)
        for bucket in buckets:
            if wanted is not None and bucket not in wanted:
                continue
            if len(history[bucket]) < WINDOW:
                history[bucket].append(seconds)
                if wanted is not None and len(history[bucket]) == WINDOW:
                    wanted.remove(bucket)
                    if not wanted:
                        return history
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
        (operation,estimate_seconds,samples,basis,low_seconds,high_seconds)
        VALUES(:operation,:estimate_seconds,:samples,:basis,:low_seconds,:high_seconds)""",
        dict(prediction, operation=operation))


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
    return dict(data, actual_seconds=actual, absolute_error_seconds=error)


def _saved(store, attempt=None):
    if not _exists(store, "dispatch_forecasts"):
        return {}
    sql = "SELECT * FROM dispatch_forecasts"
    params = ()
    if attempt is not None:
        sql += " WHERE operation IN (SELECT id FROM dispatch_operations WHERE attempt=?)"
        params = (attempt,)
    result = {}
    for row in store.db.execute(sql, params):
        data = dict(row)
        result[data.pop("operation")] = data
    return result


def _observation(saved, row):
    if row["id"] in saved:
        return saved[row["id"]]
    return dict(estimate_seconds=None, samples=0, basis="unrecorded", low_seconds=None,
                high_seconds=None, actual_seconds=_elapsed(row["started"], row["ended"]),
                absolute_error_seconds=None)


def annotate(store, attempt, operations):
    saved = _saved(store, attempt)
    for row in operations:
        row["forecast"] = _observation(saved, row)


def _summary(items):
    # Coverage counts monitored starts, including cold starts, but no legacy
    # records. Errors count all timed outcomes, including unsuccessful runs.
    recorded = sum(item["basis"] != "unrecorded" for _, item in items)
    estimated = sum(item["estimate_seconds"] is not None for _, item in items)
    errors = [item["absolute_error_seconds"] for _, item in items
              if item["absolute_error_seconds"] is not None]
    return dict(operations=len(items), completed=sum(state != "running" for state, _ in items),
                successful=sum(state in ("completed", "passed") for state, _ in items),
                recorded=recorded, estimated=estimated, scored=len(errors),
                coverage=round(estimated / recorded, 6) if recorded else None,
                mae_seconds=round(sum(errors) / len(errors), 6) if errors else None,
                median_absolute_error_seconds=round(median(errors), 6) if errors else None)


def _labels(key):
    kind, model, profiles = key
    return {"kind": kind, "model": model, "profiles": list(profiles)}


def report(store):
    """Read-only. Historical rows contribute durations but never retrospective scores."""
    history = _history(store, datetime.now(timezone.utc))
    saved = _saved(store)
    groups = defaultdict(list)
    items, queued = [], []
    tests = "e.tests" if _exists(store, "edits") else "NULL"
    join = "LEFT JOIN edits e ON e.attempt=j.attempt" if tests != "NULL" else ""
    if _exists(store, "dispatch_operations"):
        for row in store.db.execute(f"""SELECT o.id,o.started,o.ended,o.kind,o.state,j.model,{tests} AS tests
                FROM dispatch_operations o JOIN dispatch_jobs j ON j.attempt=o.attempt {join}
                ORDER BY o.id"""):
            key = signature(row["kind"], row["model"], row["tests"])
            item = row["state"], _observation(saved, row)
            items.append(item)
            groups[key].append(item)
    if _exists(store, "dispatch_jobs"):
        waiting = " OR (j.state='running' AND e.stage='waiting')" if join else ""
        for row in store.db.execute(f"""SELECT j.attempt,j.model,j.state,{tests} AS tests
                FROM dispatch_jobs j {join} WHERE j.state='queued' {waiting} ORDER BY j.seq"""):
            kind = "edit" if row["tests"] is not None else "review"
            if row["state"] == "running":
                kind = check_kind(_profiles(row["tests"]))
            key = signature(kind, row["model"], row["tests"])
            queued.append(dict(_labels(key), attempt=row["attempt"], forecast=_estimate(history, key)))
    return dict(_summary(items), groups=[
        _labels(key) | _summary(records) | {"next": _estimate(history, key)}
        for key, records in groups.items()
    ], queued=queued)
