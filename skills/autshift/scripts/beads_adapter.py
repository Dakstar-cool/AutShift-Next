# SPDX-License-Identifier: Apache-2.0
"""Convert a restricted, local bd export into a draft plan without applying it."""

from collections import Counter
import json
from pathlib import Path

from planning import validate_plan
from verify import MAX_BYTES, identifier, unique_object


def _reject_constant(_):
    raise ValueError("nonstandard JSON number")


def _records(path):
    try:
        if not path.is_file():
            raise OSError
        with path.open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    except (OSError, ValueError):
        raise ValueError("cannot read Beads snapshot as a regular file") from None
    if len(data) > MAX_BYTES:
        raise ValueError("Beads snapshot exceeds 1 MiB")
    if not data.strip():
        raise ValueError("empty Beads snapshot")

    # Split on LF only. Unicode line separators can occur inside JSON strings.
    for number, line in enumerate(data.removesuffix(b"\n").split(b"\n"), 1):
        try:
            item = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object,
                              parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise ValueError(f"line {number}: expected UTF-8 JSON with unique keys") from None
        if not isinstance(item, dict) or item.get("_type") != "issue":
            raise ValueError(f"line {number}: expected an issue from bd export")
        yield number, item


def _local_id(value):
    key = identifier(value, "Beads issue")
    if ":" in key:
        raise ValueError("external or qualified Beads IDs are unsupported")
    return key


def _check_work(item):
    if item.get("status") != "open":
        raise ValueError("only open Beads issues are supported")
    if item.get("issue_type") not in ("task", "bug", "feature", "chore"):
        raise ValueError("unsupported Beads issue type")
    if type(item.get("priority")) is not int or not 0 <= item["priority"] <= 4:
        raise ValueError("priority must be an integer from 0 to 4")
    if any(field in item for field in (
        "assignee", "lease_expires_at", "heartbeat_at", "lease_granted_node",
        "started_at", "closed_at", "defer_until",
    )):
        raise ValueError("assigned, leased, deferred or previously started work is unsupported")
    # Reject scheduling semantics which a simple depends_on graph cannot express.
    if any(item.get(field, False) is not False for field in (
        "is_blocked", "is_template", "pinned", "ephemeral", "no_history", "wisp_plane",
    )) or any(field in item for field in (
        "wisp_type", "parent", "parent_id", "await_type", "await_id", "blocked_by",
        "depends_on", "dependents", "bonded_from",
    )):
        raise ValueError("unsupported Beads state or dependency representation")
    if (item.get("work_type", "mutex") != "mutex"
            or item.get("mol_type", "work") != "work"
            or item.get("storage_class", "versioned") != "versioned"):
        raise ValueError("unsupported Beads scheduling or storage mode")


def _dependencies(item, task_id):
    edges = item.get("dependencies", [])
    if not isinstance(edges, list):
        raise ValueError("dependencies must be an array")
    required = set()
    for edge in edges:
        if not isinstance(edge, dict) or edge.get("type") != "blocks":
            raise ValueError("only explicit blocks dependencies are supported")
        if edge.get("issue_id") != task_id:
            raise ValueError("dependency source does not match the issue")
        prerequisite = _local_id(edge.get("depends_on_id"))
        if prerequisite == task_id or prerequisite in required:
            raise ValueError("self-dependency or duplicate dependency")
        required.add(prerequisite)
    if type(item.get("dependency_count")) is not int or item["dependency_count"] != len(required):
        raise ValueError("missing or inconsistent dependency_count")
    return sorted(required)


def import_beads(path: Path, *, version: int, goal: str) -> dict:
    """Return a review-only draft for all rows, or reject the entire snapshot."""
    tasks, expected_incoming = {}, {}
    incoming = Counter()
    for number, item in _records(path):
        try:
            key = _local_id(item.get("id"))
            if key in tasks:
                raise ValueError("duplicate issue ID")
            _check_work(item)
            dependencies = _dependencies(item, key)
            incoming.update(dependencies)
            tasks[key] = {
                "id": key, "required": ["review"], "depends_on": dependencies,
                "priority": item["priority"], "resources": {},
            }
            expected_incoming[key] = item.get("dependent_count")
        except ValueError as exc:
            raise ValueError(f"line {number}: {exc}") from None
    draft = {"v": 1, "plan": version, "goal": goal, "tasks": [tasks[k] for k in sorted(tasks)]}
    validate_plan(draft)
    for key, count in expected_incoming.items():
        if type(count) is not int or count != incoming[key]:
            raise ValueError("missing or inconsistent dependent_count")
    return draft
