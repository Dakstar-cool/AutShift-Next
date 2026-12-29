# Coordinate a local development shift

Use the [local CLI](../scripts/shift.py) when the project needs durable assignments, recovery or a handoff. A single check with [verify.py](handoff.md) is sufficient for an isolated result. Both paths use the Python standard library. The ledger is optional, local to one project and operated by a trusted coordinator. It does not create chats, start programs on behalf of workers, grant permissions or monitor them between invocations.

## Trust and installation

The optional [Windows dispatcher](dispatcher.md) adds a queue to this ledger. Read-only single-slot use requires schema 2. [Parallel slots and edits](parallel.md) upgrade the database to schema 3. Back up an idle database first and use matching versions of all scripts. For managed attempts use the dispatcher for submission, interruption and recovery. Use this CLI for planning, status, evidence checks and reconciliation of confirmed failures.

- Use Python 3.12 or newer with `-I -B`. Use an absolute path to the installed `scripts/shift.py`. Install the entire skill folder, including its sibling modules. The examples below use a repository checkout and uv.
- Keep the ledger, private reports and approved plan outside the workers' write scope. Prefer a local, access-controlled directory outside the checkout. Avoid network filesystems and synced directories. Newly created databases should be protected by the owning account. A SQLite file, its journal and the history may contain private identifiers.
- Match the project, host and actual worker before acting. Choose opaque task, owner, thread and turn IDs. Never put secrets in identifiers. Use a single source for the approved scope and one authority for dispatch. A Beads export is a draft. If Beads already controls dispatch, keep this ledger observational or use just the handoff checker.
- A reservation records intent. No command in this module creates a sandbox or prevents another process from writing. For shared files, coordinate worktrees and enforce a single writer separately. Obtain independent evidence and the actual build ID, verify the integrated version and handle required human review explicitly.

## Try a complete handoff

The following commands are reproducible from the repository root with a fresh `session.db`. In this example the first owner never starts writing. The second receives a fresh attempt and finishes a simulated Codex turn. No external actions are necessary. Never use `--stopped` on real work until you have checked all writers, processes and partial artifacts.

~~~sh
uv run python -I -B skills/autshift/scripts/shift.py --db session.db init --plan examples/shift/plan.json
uv run python -I -B skills/autshift/scripts/shift.py --db session.db claim --plan 4 --task AP-03 --owner day --attempt a6
uv run python -I -B skills/autshift/scripts/shift.py --db session.db handoff --from-attempt a6 --attempt a7 --owner night --stopped
uv run python -I -B skills/autshift/scripts/shift.py --db session.db start --attempt a7 --thread thread-1 --turn turn-1
uv run python -I -B skills/autshift/scripts/shift.py --db session.db finish --attempt a7 --event examples/shift/turn.json
uv run python -I -B skills/autshift/scripts/shift.py --db session.db accept --attempt a7 --candidate build-114 --report examples/handoff/report.json --evidence examples/handoff/evidence.json
uv run python -I -B skills/autshift/scripts/shift.py --db session.db show --candidate build-114
uv run python -I -B skills/autshift/scripts/shift.py --db session.db show --candidate build-115
~~~

For `build-114`, `goal_verified` is true for AP-03 and AP-04 is eligible for a resource assessment. Without a snapshot its decision is `inspect`. For `build-115` the goal needs verification again and AP-04 waits. This is a read-time projection. The original evidence is still recorded for build-114. Without a candidate, `goal_verified` is null and previously accepted checks remain pending in this view. A verified goal covers that goal and its prerequisites, not every task in the plan or approval to publish.

## Ledger commands

Use `shift.py --db PATH COMMAND`. Commands emit JSON on success. A changed plan requires explicit user authorization or delegation under the existing agreement. Status updates never modify scope.

| Command and arguments | Effect |
|---|---|
| `init --plan FILE` | Create a new database from an approved plan. Refuse existing files, including empty ones. |
| `plan [--version N]` | Read the current plan or an earlier snapshot. |
| `revise --previous N --plan FILE` | Require the current version and a strictly larger new version. Finish or safely reconcile outstanding work first. All tasks in the new plan reopen. Previous plans, attempts and events stay in history. |
| `show [--candidate ID] [--snapshot FILE]` | Report the current view, blockers, recorded checks, cursor and recommended batch. Check resources on the actual host, then supply fresh JSON from resources.py. |
| `claim --task ID --plan N --owner ID --attempt ID` | Atomically reserve open work with a never-used attempt ID. Include the candidate for dependent tasks. Check the returned assignment before dispatch. |
| `assignment --attempt ID` | Export the current assignment in verify.py format, including the epoch. Pass only the necessary fields to the worker. |
| `start --attempt ID [--thread ID --turn ID]` | Record an observed start. Both Codex IDs are required together. An identical active binding is idempotent. Inspect the state and prerequisites before any actual dispatch. |
| `finish --attempt ID --event FILE` | Import a matching App Server terminal notification. Repeating the same outcome is idempotent. A different outcome conflicts. |
| `finish --attempt ID --outcome completed` | Record manual completion without a bound Codex turn. Allowed outcomes are completed, failed and interrupted. Completion leads to review. |
| `accept --attempt ID --report FILE --evidence FILE --candidate ID [--after-check N]` | Compare trusted records using verify.py. A different report context is rejected. Only a complete matching check can verify this task. |
| `stop --attempt ID --stopped` | Record independent confirmation that no writer remains. This sends no signal. Use after failure, interruption, cancellation or abandonment. |
| `handoff --from-attempt OLD --attempt NEW --owner ID --stopped` | Confirm the stop and issue a new assignment in one transaction. Supply the candidate for any prerequisites. On failure neither change is committed. |
| `history [--after N] [--limit N]` | Return events ordered by sequence number, excluding the supplied cursor. Default limit 100, maximum 500. Continue from the last returned sequence. |

Use `--git PATH` instead of `--candidate ID` for a trusted clean checkout. This reads the full HEAD commit and checks tracked and visible untracked changes. Keep this checkout idle. Git ignores ignored files and may omit uninitialized submodules. Use the actual build digest if the commit does not identify all inputs. For file-based observations and plan documents, use UTF-8 regular files up to 1 MiB.

## Check and retry rules

- For the first check, omit `--after-check`. For a changed verification, read the current `tasks[].last_check.seq`, review the new result, then supply that number. This prevents a delayed retry from silently replacing a newer failure. An identical verdict and references add no event. A matching explicit failed check requires a fresh attempt. Complete a handoff or confirm a stop, then obtain new evidence. New evidence must identify the new attempt and epoch.
- If the connection drops after claim, inspect `show` and `history` before retrying. An assigned task stays reserved across restarts. An external process may have started before its receipt arrived. Reconcile against its actual state. If the owner cannot be established, leave it reserved and continue unrelated work.
- Failed or interrupted work is unavailable for retry until the coordinator confirms the writer stopped. An expired deadline and a lost connection are insufficient. Preserve partial work before transfer. A late outcome from a superseded attempt cannot update the new one.
- Use a new plan version for a different scope. Keep the approved plan in its source tracker. Do not copy closed or cancelled work into a new plan as fresh work. Reconfirm criteria and identities before accepting new evidence.
- On interruption, keep the database and any adjacent SQLite journal together. Back up with SQLite's backup API or an equivalent trusted tool while coordination is paused. Test recovery on an isolated copy. An unknown schema, corrupt database or missing ledger is grounds to stop automatic assignment. This version never migrates or deletes a ledger automatically.

## Plan format and recommendations

~~~json
{"v":1,"plan":1,"goal":"release","tasks":[
  {"id":"api","required":["contract"],"depends_on":[],"priority":2,"resources":{}},
  {"id":"release","required":["install"],"depends_on":["api"],"priority":0,"resources":{"memory_mib":2048}}
]}
~~~

Use 1–500 tasks. All fields are required. Task IDs and criterion IDs follow the [handoff format](handoff.md). Dependencies must exist and form an acyclic graph. Lower priority numbers come first within a group, from 0 to 4. The goal and its prerequisites take precedence. Declare positive incremental requirements for `cpu`, `memory_mib`, `disk_mib` and `vram_mib` where applicable. An empty object makes no resource claim. It is not proof that a task is cheap.

`start` in recommendations means the declared demand fits the estimated batch. `inspect` indicates missing, stale or unreliable data. `wait` means a known shortage. Recommendations do not enforce limits. New claims must still obey the coordinator's resource policy. Only use fresh readings from the matching host and execution environment.

## Exit codes

| Code | Interpretation |
|---|---|
| 0 | Command applied or read successfully. Inspect its result. A recorded failure is a successful recording. |
| 1 | Incomplete verification was recorded. Read the unresolved criteria. |
| 2 | Invalid input, file or invocation. No verdict. |
| 3 | Conflict, stale version or unmet prerequisites. Reconcile before retrying. |
| 4 | Storage error. Check availability, ownership, permissions and integrity. |

An absent response leaves the effect uncertain. Query the ledger before taking the next action.
