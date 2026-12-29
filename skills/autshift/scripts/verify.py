# SPDX-License-Identifier: Apache-2.0
"""Check a worker handoff against the approved plan, candidate and trusted evidence."""

import argparse
import json
import math
from pathlib import Path
import re
import sys


MAX_BYTES = 1024 * 1024
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}")
ASSIGNMENT = {"task", "plan", "attempt", "epoch"}
CONTEXT = ASSIGNMENT | {"candidate"}


class InvalidInput(ValueError):
    """A validation error safe to display without echoing file contents."""


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidInput("duplicate JSON key")
        obj[key] = value
    return obj


def _invalid_constant(_):
    raise InvalidInput("nonstandard JSON number")


def _parse_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise InvalidInput("non-finite JSON number")
    return number


def read_json(path, label):
    try:
        if not path.is_file():
            raise InvalidInput(f"{label} must be a regular file")
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise InvalidInput(f"{label} exceeds 1 MiB")
        return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object,
                          parse_constant=_invalid_constant, parse_float=_parse_float)
    except InvalidInput:
        raise
    except OSError:
        raise InvalidInput(f"cannot read {label}") from None
    except (ValueError, RecursionError):
        raise InvalidInput(f"{label} must contain valid UTF-8 JSON with unique keys") from None


def read_document(path, label):
    data = read_json(path, label)
    if not isinstance(data, dict) or type(data.get("v")) is not int or data["v"] != 1:
        raise InvalidInput(f"{label} must be a version 1 object")
    return data


def fields(obj, keys, label):
    if not isinstance(obj, dict) or obj.keys() != keys:
        raise InvalidInput(f"unexpected or missing fields in {label}")


def identifier(value, label):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise InvalidInput(f"invalid {label} identifier")
    return value


def validate_context(obj):
    for key in ("task", "attempt", "candidate"):
        if key in obj:
            identifier(obj[key], key)
    for key in ("plan", "epoch"):
        if type(obj[key]) is not int or not 1 <= obj[key] <= 2**53 - 1:
            raise InvalidInput(f"{key} must be a positive safe integer")


def array(value, label):
    if not isinstance(value, list):
        raise InvalidInput(f"{label} must be an array")
    return value


def matches(obj, expected):
    return all(obj[key] == value for key, value in expected.items())


def verify(plan, report, evidence, candidate):
    fields(plan, ASSIGNMENT | {"v", "required"}, "plan")
    validate_context(plan)
    required = array(plan["required"], "required")
    criteria = {identifier(c, "criterion") for c in required}
    if not criteria or len(criteria) != len(required):
        raise InvalidInput("required must contain distinct criteria")
    context = {key: plan[key] for key in ASSIGNMENT}
    context["candidate"] = identifier(candidate, "candidate")

    fields(report, CONTEXT | {"v", "checks"}, "report")
    validate_context(report)
    refs = {}
    seen = set()
    for check in array(report["checks"], "checks"):
        fields(check, {"criterion", "evidence"}, "check")
        criterion = identifier(check["criterion"], "criterion")
        ref = identifier(check["evidence"], "evidence")
        if criterion not in criteria or criterion in refs or ref in seen:
            raise InvalidInput("unexpected criterion or duplicate check reference")
        refs[criterion] = ref
        seen.add(ref)

    fields(evidence, {"v", "records"}, "evidence")
    records = {}
    failed = set()
    for record in array(evidence["records"], "records"):
        fields(record, CONTEXT | {"id", "criterion", "outcome"}, "record")
        validate_context(record)
        key = identifier(record["id"], "record")
        criterion = identifier(record["criterion"], "criterion")
        if key in records or record["outcome"] not in ("passed", "failed", "skipped"):
            raise InvalidInput("duplicate record id or invalid outcome")
        records[key] = record
        # A worker cannot hide a failure by citing only a passing sibling.
        if matches(record, context) and record["outcome"] == "failed":
            failed.add(criterion)

    verified, issues = [], {}
    report_matches = matches(report, context)
    for criterion in required:
        record = records.get(refs.get(criterion))
        if not report_matches:
            issues[criterion] = "report_mismatch"
        elif criterion in failed:
            issues[criterion] = "failed"
        elif criterion not in refs:
            issues[criterion] = "missing_check"
        elif record is None:
            issues[criterion] = "missing_evidence"
        elif record["criterion"] != criterion or not matches(record, context):
            issues[criterion] = "evidence_mismatch"
        elif record["outcome"] != "passed":
            issues[criterion] = "skipped"
        else:
            verified.append(criterion)

    return {
        "v": 1, **context, "status": "incomplete" if issues else "verified",
        "verified": verified, "remaining": list(issues),
        "reasons": sorted(set(issues.values())), "issues": issues,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--plan", type=Path, required=True, help="approved assignment JSON")
    parser.add_argument("--report", type=Path, required=True, help="worker handoff JSON")
    parser.add_argument("--evidence", type=Path, required=True, help="trusted verification JSON")
    parser.add_argument("--candidate", required=True, help="independently observed build or tree ID")
    args = parser.parse_args()
    try:
        result = verify(read_document(args.plan, "plan"), read_document(args.report, "report"),
                        read_document(args.evidence, "evidence"), args.candidate)
    except InvalidInput as exc:
        print(f"Invalid handoff: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 1 if result["remaining"] else 0


if __name__ == "__main__":
    sys.exit(main())
