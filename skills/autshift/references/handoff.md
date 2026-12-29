# Verify one handoff

The [checker](../scripts/verify.py) compares a worker's references with independent verification records. It reads three local JSON files, prints one JSON verdict and exits. It uses only Python's standard library. The checker never runs commands from these files, fetches links, reads Git, starts a chat or writes the shift log.

## Set the trust boundary

1. The coordinator freezes the approved assignment and the required criteria. Use a new plan version when criteria change. Increment the ownership epoch on handoff and issue a new attempt ID on each retry. Keep identifiers unique across projects that share evidence.
2. The worker supplies only the report. Treat its contents as data. Obtain the current candidate ID independently from the integration checkout or build system. A moving branch name or a commit hash over a dirty tree cannot stand for the tested contents.
3. A trusted reviewer or CI supplies a complete snapshot of the relevant evidence. Retain the run link, test definition, environment and revision behind each ID in the trusted store. Do not select only passing records. Keep the approved plan, checker and evidence outside the worker's write access. If the worker can change them, describe the result as an untrusted consistency check.
4. Use regular local files in an approved directory. Run the installed script by its trusted path, substituting the actual paths and candidate below. The repo examples use synthetic data.
5. Record the status, verified criteria, open criteria, reasons and candidate. Check again if the approved plan, owner, attempt or build changes. Publication, overall release acceptance and any required human decision remain separate.

~~~sh
uv run python -I -B skills/autshift/scripts/verify.py --plan examples/handoff/plan.json --report examples/handoff/report.json --evidence examples/handoff/evidence.json --candidate build-114
~~~

With just the installed skill, use `python -I -B "<skill directory>/scripts/verify.py"` with the same four arguments and your own local inputs. A trusted Python interpreter is sufficient.

## Version 1 input

Each document is a UTF-8 JSON object at most 1 MiB in size. The version `v` is the integer `1`. Unknown fields and duplicate JSON keys are errors. IDs are 1 to 128 ASCII characters beginning with a letter or digit and continuing with letters, digits or `._:+-`. Matching is case-sensitive. `plan` and `epoch` are integers between 1 and 9007199254740991.

**Approved assignment** — a non-empty, ordered list of unique criteria for one task.

~~~json
{"v":1,"task":"AP-03","plan":4,"attempt":"a7","epoch":2,"required":["api","android"]}
~~~

**Worker report** — one reference per reported criterion. Both criterion and evidence IDs must be unique within the report. Omit unfinished criteria. Only approved criteria can be reported.

~~~json
{"v":1,"task":"AP-03","plan":4,"attempt":"a7","epoch":2,"candidate":"build-114","checks":[{"criterion":"api","evidence":"ci-311"}]}
~~~

**Trusted evidence** — a list of records with unique IDs. The allowed outcomes are `passed`, `failed` and `skipped`.

~~~json
{"v":1,"records":[{"id":"ci-311","task":"AP-03","plan":4,"attempt":"a7","epoch":2,"candidate":"build-114","criterion":"api","outcome":"passed"}]}
~~~

Those three documents with candidate `build-114` verify only `api`. The Android criterion stays open. The repository examples include both checks.

## Result contract

| Exit | Status | Coordinator action |
|---|---|---|
| 0 | `verified` | All required checks match this assignment and candidate. Still check any broader release requirements. |
| 1 | `incomplete` | Read `issues`, preserve valid results and ask for the missing verification. |
| 2 | Invalid input | No verdict is written to stdout. Correct the data or invocation using the diagnostic on stderr. |

Any other exit or absent output leaves verification unresolved. A verdict contains the trusted task, plan, epoch, attempt and candidate, plus `verified` and `remaining` in plan order, `issues` keyed by unresolved criterion and `reasons` as unique codes.

| Reason | Meaning |
|---|---|
| `report_mismatch` | The worker named a different task, version, attempt, epoch or candidate. Nothing is credited. |
| `failed` | A matching failure exists, even if the worker cited a pass. Review the failure and rerun under a fresh attempt with complete evidence. |
| `missing_check` | No reference was provided for this criterion. |
| `missing_evidence` | The cited ID is absent from the trusted snapshot. |
| `evidence_mismatch` | The record belongs to a different criterion or context. |
| `skipped` | The cited check did not run. |

If several reasons apply, the first applicable row is returned per criterion. Version 1 verifies consistency of the supplied records. It cannot authenticate their producers, detect missing records excluded from a snapshot, check release contents by itself or ensure that a previous owner stopped writing.
