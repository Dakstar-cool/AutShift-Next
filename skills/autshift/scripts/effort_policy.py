# SPDX-License-Identifier: Apache-2.0
"""Deterministic effort recommendations for an approved task, without a model call."""

import json
import re

import build_profiles


# Only the operator's brief is scanned. Do not treat retrieved source code or
# paths as instructions, log matched strings, or feed priority into complexity.
_HIGH_RISK = re.compile(
    r"\b(?:auth(?:entication|orization)?|permissions?|credentials?|security|race condition|"
    r"concurren\w*|deadlocks?|migrat\w*|architectur\w*|distributed|"
    r"авторизац\w*|аутентификац\w*|безопасност\w*|прав[ао] доступа|"
    r"гонк\w*|взаимоблокиров\w*|параллел\w*|миграци\w*|архитектур\w*)\b", re.I)
_BOUNDARY = re.compile(
    r"\b(?:compatibil\w*|backwards?|overflow\w*|validat\w*|serializ\w*|deserializ\w*|"
    r"parser\w*|invariants?|rollback|совместим\w*|переполн\w*|валидац\w*|"
    r"сериализац\w*|десериализац\w*|парсер\w*|инвариант\w*|откат\w*)\b", re.I)


def recommend(prompt, *, context, edit, task, phase, generation, continued):
    """Choose the highest applicable tier. Return only closed, non-content labels."""
    raw = prompt.encode("utf-8")
    if context is not None:
        raw = raw[:context["prompt_bytes"]]
    brief = raw.decode("utf-8")
    files = len(json.loads(edit["paths"])) if edit else 0
    checks = json.loads(edit["tests"]) if edit else []
    sources = context["files"] if context else 0
    selected = context["selected_bytes"] if context else 0
    high, medium = [], []
    if _HIGH_RISK.search(brief):
        high.append("sensitive_change")
    if _BOUNDARY.search(brief):
        medium.append("data_boundary")
    if generation >= 2:
        high.append("repeated_repair")
    elif phase == "repair" or generation:
        medium.append("repair")
    if continued:
        medium.append("continuation")
    if task["depends_on"]:
        (high if len(task["depends_on"]) >= 3 else medium).append("dependencies")
    if max(files, sources) >= 2:
        (high if max(files, sources) >= 5 else medium).append("multiple_files")
    if len(checks) >= 3:
        (high if len(checks) >= 6 else medium).append("many_checks")
    if any(build_profiles.parse(s).kind not in ("unittest", "pytest", "node") for s in checks):
        medium.append("project_build")
    if len(raw) > 1024 or selected > 4096:
        (high if len(raw) > 4096 or selected > 16384 else medium).append("large_input")
    if not edit and not sources:
        medium.append("unknown_review_scope")
    return {"preferred": "high" if high else "medium" if medium else "low",
            "signals": high + medium or ["bounded_scope"]}


def resolve(client, model, recommendation):
    """Negotiate once against the visible catalog. Never forward the word auto."""
    preferred = recommendation["preferred"]
    model, chosen = client.catalog_effort(model, preferred=preferred)
    if chosen is None:
        resolution = "server_default"
    elif chosen != preferred:
        resolution = "nearest_supported"
    else:
        resolution = "matched"
    return model, dict(recommendation, selected=chosen, resolution=resolution)
