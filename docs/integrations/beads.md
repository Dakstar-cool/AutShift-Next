# Import a Beads snapshot

The [adapter](../../skills/autshift/scripts/beads_adapter.py) reads a local JSONL file and prints a draft through the shift CLI. It never contacts Beads, claims work, closes an issue or applies the plan. A snapshot cannot establish current ownership or readiness.

## Try the two-task example

From the AutShift repository root, preview the [synthetic export](../../examples/shift/beads.jsonl).

```sh
uv run python -I -B skills/autshift/scripts/shift.py import-beads --input examples/shift/beads.jsonl --plan 1 --goal bd-release
```

In the result, `bd-release` depends on `bd-api`. Priority 0 is highest and 4 is lowest. The prerequisite still runs first if the plan is approved and executed.

**Review before applying.** Compare all IDs, dependencies, priorities and the goal with the live tracker. Confirm there is a single owner of dispatch. Replace the placeholder criterion `review` with agreed checks and fill in resource needs for heavy operations. An empty resources object means no requirements were supplied. Save the approved JSON as UTF-8 in `plan.json`. To initialize a new local session explicitly, run this separate command.

```sh
uv run python -I -B skills/autshift/scripts/shift.py --db session.db init --plan plan.json
```

## Use your own export

Run `bd export -o beads.jsonl` in the Beads project. Keep the export private and outside version control. It may contain comments, personal data and internal instructions. Pass its path as `--input`, choose a positive plan number and set `--goal` to an exported issue ID. Use a fresh snapshot after changes. The importer keeps local IDs, priorities and prerequisite IDs only. It drops titles, notes, comments, owner details, metadata and embedded instructions. Use non-sensitive IDs.

The supported subset is deliberately narrow.

- A regular UTF-8 JSONL file up to 1 MiB, one object per line, up to 500 distinct issues. Each must have `_type: issue`, `status: open`, an integer priority from 0 to 4, and `issue_type` of `task`, `bug`, `feature` or `chore`.
- Use unassigned durable work without leases, deferrals, prior start or closure timestamps, pins, templates, gates or special scheduling modes. Closed and in-progress records reject the entire snapshot. Silently importing them could duplicate work or skip a prerequisite.
- Each optional `dependencies` array may contain only `blocks` edges. The row ID must equal `issue_id`. The prerequisite is `depends_on_id`. Both ends must exist locally. The required `dependency_count` and `dependent_count` must match outgoing and incoming edges. Cycles, duplicate edges, qualified IDs, parent relationships, conditional edges and other relation types fail validation.

The standard export includes multiple statuses. A single closed or assigned issue makes the whole export ineligible. A filtered set must still include both ends of all edges and satisfy both counts. If the project mixes supported and unsupported issues, prepare a separate reviewed plan in AutShift. Never strip blocking edges or change tracker statuses just to pass validation. The adapter does not infer scheduling rules from labels, metadata or custom fields.

## Source and compatibility

The interchange contract was checked against Beads commit [0c7c593](https://github.com/gastownhall/beads/tree/0c7c59330f4d47d492923af2575eee1e7051941f), [MIT](https://github.com/gastownhall/beads/blob/0c7c59330f4d47d492923af2575eee1e7051941f/LICENSE). See the [export command](https://github.com/gastownhall/beads/blob/0c7c59330f4d47d492923af2575eee1e7051941f/docs/cli-reference/export.md), [record writer](https://github.com/gastownhall/beads/blob/0c7c59330f4d47d492923af2575eee1e7051941f/cmd/bd/export.go#L191-L229) and [edge and count definitions](https://github.com/gastownhall/beads/blob/0c7c59330f4d47d492923af2575eee1e7051941f/internal/types/types.go#L1216-L1277). The adapter follows the Beads convention of carrying explicit dependency edges alongside counts. It contains no upstream code. [Tests](../../tests/test_beads_adapter.py) use synthetic input and require no Beads installation.
