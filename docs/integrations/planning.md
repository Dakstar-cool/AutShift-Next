# Choose the next tasks

The [planner](../../skills/autshift/scripts/planning.py) answers two questions. Which tasks have verified prerequisites for this candidate? Which of those could share the next batch under the declared resource estimates? A recommendation grants no permission, claims no task and starts no process. The ledger checks dependencies again at claim time. The coordinator remains responsible for resource checks.

## Try a plan

Save this example as `plan.json` in a scratch checkout. Use a new local session database. The example requests one review of a release after an API check and a UI check. Documentation work is independent.

```json
{
  "v": 1,
  "plan": 1,
  "goal": "release",
  "tasks": [
    {"id": "release", "required": ["review"], "depends_on": ["api", "ui"], "priority": 0, "resources": {}},
    {"id": "docs", "required": ["links"], "depends_on": [], "priority": 0, "resources": {}},
    {"id": "api", "required": ["tests"], "depends_on": [], "priority": 1, "resources": {"cpu": 2, "memory_mib": 2048}},
    {"id": "ui", "required": ["preview"], "depends_on": [], "priority": 2, "resources": {"cpu": 2, "memory_mib": 2048}}
  ]
}
```

Run from the checkout root. Supply the actual candidate you observed. Here `build-114` is an example build ID. Alternatively use `--git /trusted/checkout` to identify a clean checkout. Use a separate directory outside the checkout for the session and generated files when checking Git cleanliness.

```sh
uv run python -I -B skills/autshift/scripts/shift.py --db session.db init --plan plan.json
uv run python -I -B skills/autshift/scripts/resources.py > snapshot.json
uv run python -I -B skills/autshift/scripts/shift.py --db session.db show --snapshot snapshot.json --candidate build-114
```

Use UTF-8 for the files. Omit `--snapshot` for a dependency-only view. Add `--nvidia` to the resource probe for local GPU work. Ensure the probe measures the host and paths that will actually run the jobs. The [probe](../../skills/autshift/scripts/resources.py) needs `psutil` for CPU load and memory. It still reports disk space without that package.

With eight logical CPUs, a peak sample of 25% and 4096 MiB of available memory, the budget is five CPU slots and 3072 MiB. Assuming all tasks are open and the snapshot is fresh, the `recommendations` array reads as follows.

```json
[
  {"task": "api", "for_goal": true, "decision": "start", "reasons": []},
  {"task": "ui", "for_goal": true, "decision": "wait", "reasons": ["insufficient_memory_mib"]},
  {"task": "docs", "for_goal": false, "decision": "start", "reasons": []}
]
```

The release waits for both ancestors. The API job leaves 1024 MiB, too little for the UI job. Documentation has no declared resource demand. Recheck after the API job finishes.

## Plan and state contract

All keys in the example are mandatory at the plan and task levels. Extra keys are rejected. Use `v` equal to 1 and a positive integer `plan` up to 2⁵³ − 1. The plan holds 1–500 distinct tasks. The goal and each dependency must name a task in this plan. Dependency cycles and duplicate dependencies are invalid. Each task needs at least one distinct criterion in `required`. IDs use the [verifier's](../../skills/autshift/scripts/verify.py) ASCII pattern `[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}`. Priorities are integers from 0 (highest) to 4 (lowest). Resource keys are optional inside `resources`, and each declared amount is a positive integer up to 2⁵³ − 1. Boolean values cannot stand in for integers.

For Python callers, `validate_plan(data)` returns `None` on success. `recommend(plan, states, snapshot=None, *, now=None)` takes one state per task and returns a new list. Use a timezone-aware `datetime` for reproducible evaluations. Invalid plans, state maps and caller clocks raise `ValueError`. Neither function edits its inputs.

1. Consider only `open`, `failed` and `interrupted` tasks whose entire dependency chain is `verified` for the same candidate. A failed or interrupted task still needs a diagnosis and a safe handoff before retry. The other states are `assigned`, `running` and `review`.
2. Rank the goal and its transitive prerequisites first. Within each group, use ascending priority and break ties in original plan order. A task waiting for resources leaves room for later tasks that fit.
3. Deduct all `assigned` requests before ranking new starts. A `start` consumes every declared amount for this one evaluation. A `wait` or `inspect` consumes nothing. Repeated calls do not retain reservations. Refresh the ledger and snapshot before acting on an earlier recommendation.

## How to read the resource estimate

Use incremental peak demand, including intermediate files. Empty `resources` means the coordinator has declared no additional demand in these four dimensions. Assign it only when that assumption is appropriate.

| Key | Budget before assignments | Limitation |
|---|---|---|
| `cpu` | Multiply logical CPUs by the idle fraction at the busiest of three samples, round down and leave one slot free. | A short sample can miss future CPU spikes. |
| `memory_mib` | Available memory less 1024 MiB. | Actual process peaks can change after sampling. |
| `disk_mib` | Smallest reported free space across measured volumes less 1024 MiB. Any unknown location makes this estimate unknown. | Give the probe a `--path` for extra build and cache locations. One shared budget conservatively covers all measured paths. |
| `vram_mib` | Largest valid free-memory reading on a single NVIDIA card less 512 MiB. Never add cards together. | Check device selection manually. The planner cannot pin jobs, monitor remote cards or guarantee compute throughput. |

These illustrative reserves are floors for headroom. Budgets never drop below zero. Current utilization from `running` jobs already contributes to the readings, so the planner does not subtract their full estimates again. It cannot infer their remaining growth or tell whether a process started after sampling. Check that headroom separately, together with account limits, container limits, ports, devices, shared databases and review capacity.

For a task with declared demand, `time_utc` must be a timezone-aware ISO timestamp aged 0–30 seconds inclusive. `inspect` asks the coordinator to obtain better information. Reasons include `snapshot_missing`, `snapshot_time_unknown`, `snapshot_future`, `snapshot_stale` and `unknown_<key>`. Missing, null or inconsistent readings never supply capacity. Known shortfalls produce `insufficient_<key>` and `wait`. When both apply, `inspect` takes precedence and reports both sets of reasons. A measured zero is a known shortfall.

## Design references and checks

The target-first order draws on [Snakemake's dependency prioritization at 308320c](https://github.com/snakemake/snakemake/blob/308320c9e8cd9df5f1628b589f6d2c0484475535/src/snakemake/dag.py#L1689-L1704) ([MIT](https://github.com/snakemake/snakemake/blob/308320c9e8cd9df5f1628b589f6d2c0484475535/LICENSE.md)). Single-card fit and headroom draw on [gpuq's scheduling description at 0d8187e](https://github.com/Weidows/gpuq/blob/0d8187e0a29c5102c13e464c5157fc431e78bdf4/README.md#L147-L164) ([MIT](https://github.com/Weidows/gpuq/blob/0d8187e0a29c5102c13e464c5157fc431e78bdf4/LICENSE)). Both are conceptual references. This implementation uses the Python standard library and local verification helpers. No source was copied and neither project is a runtime dependency.

Run the [fixed-clock tests](../../tests/test_planning.py) from the repository root.

```sh
uv run --offline python -B -m unittest discover -s tests -p test_planning.py -v
```
