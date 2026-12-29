# Repair a failed edit and estimate operation times

By default, a failed check stops new dispatches while active work finishes. For a trusted edit with a reproducible test, you can authorize a limited number of additional Codex turns up front. Each turn consumes account allowance and needs its own Git worktree. Only the operator can select a result for integration.

## Authorize one repair

Follow the [parallel edit setup](parallel.md). Use a clean, trusted checkout, a private ledger outside all Git checkouts and an approved task with a fresh attempt ID. Keep the tests under coordinator control. Checks run with **your account permissions** and can execute edited code. The dispatcher rejects any overlap between editable paths and check files. This check cannot protect every dependency a test loads.

With a positive repair limit, **every** [check](portable.md) must name a unittest, pytest or Node test file, such as `tests/test_parser.py`, `pytest:tests/test_parser.py` or `node:tests/parser.test.mjs`. Including even one Gradle, CTest, Go or Cargo profile rejects the submission. Use those profiles during integration or on a regular edit with repairs disabled.

The Windows PowerShell example uses absolute paths. Set `$python` to Python 3.12+ with `psutil`, `$worker` to the installed `scripts/dispatcher.py`, `$db` to the initialized ledger, `$repo` to the checkout and `$codex` to the trusted executable. Supply your own task, paths and approved brief files. Submit once.

~~~powershell
& $python -I -B $worker --db $db submit-edit --cwd $repo --plan 1 --task parser --attempt p1 --prompt-file $brief --allow-file src/parser.py --check tests/test_parser.py --max-repairs 1 --repair-file $repairBrief
& $python -I -B $worker --db $db serve --cwd $repo --codex $codex --allow-edits --adaptive --cpu-percent 40 --memory-mib 2048 --idle 15
& $python -I -B $worker --db $db status
& $python -I -B $worker --db $db result --attempt p1
~~~

- `--max-repairs` accepts 0–3 additional attempts. The default is 0. With 1, the initial edit and at most one repair can run. Both FIFO and [adaptive dispatch](adaptive.md) support repairs. For FIFO omit `--adaptive` and the `psutil` requirement.
- `--repair-file` requires a positive limit. Its trusted text **replaces** the original brief for each repair. Include the intended behavior, constraints and any verified reproduction steps. Omit the option to reuse the original brief. Both files must be nonempty UTF-8, at most 64 KiB each, with no NUL. Keep instructions private and free of secrets.
- Select [platform limits](limits.md) for `serve` or `start` and again for `integrate`. When restarting, keep `--adaptive` if the preceding attempt used adaptive dispatch. If its turn or checks used Linux cgroup quotas, the repair requires a verified cgroup too. Use the same guest and guest paths throughout a Lima run.

## Follow the attempts

1. A completed dispatcher-owned edit turn must have a recorded chat, model and validated Git snapshot. Only a confirmed `test_failed` can trigger a repair. The failing profile itself must report at least one test run without a skip. The dispatcher needs a unittest failure, a failure confirmed by the pytest report or a Node assertion with `ERR_ASSERTION`. An exit code alone is insufficient. The dispatcher records the eligible check in `edit.checks.failed_check`. It sends the check name, failure category, attempt number and trusted instructions to the new chat. It does not forward test output, stack traces or the previous response.
2. The handoff creates a new attempt in the ledger. At launch the dispatcher opens a fresh detached worktree at the **original base**, restoring the last failed snapshot as unstaged changes. It never copies the previous worker's directory. The new chat uses the recorded model and the same allowed files and checks. The coordinator starts the approved batch from the beginning and stops at the first failure.
3. Read the `repair` object in the JSON returned by `result`. It includes `root`, `parent`, `generation` (0 for the original), `maximum`, `attempts`, `latest` and the current attempt's `reason`. A parent marked `superseded` retains its failure. Query `result --attempt ID` with the ID from `repair.latest` to see the current outcome. A queued repair may still need capacity or a dispatcher restart. Avoid submitting it again.

Use `status` for the whole queue. Each participating job shows `repair_root`, `repair_number`, `max_repairs` and `repair_reason`. To cancel a queued repair, use `interrupt --attempt ID` with its exact ID. A general `shutdown` can leave pending work queued.

| Observation | Next step |
|---|---|
| `edit.stage=passed` | Inspect the diff, changed files and check results. Wait for `status` to show `active=false`. |
| `edit.error=repeated_snapshot` | The Git tree matches an earlier snapshot in this chain, even if the commit IDs differ. No checks or further repairs run for that repeated tree. Review the cause. |
| `repair.reason=turn_timeout` | Completion arrived after the deadline. The result may still be checked, but it cannot trigger another repair. |
| `limit_reached`, `operator_control` or `ineligible` | Inspect the latest attempt. A shutdown request, steering or interruption request, changed checkout, invalid snapshot, missing tests, timeout or runner failure can prevent another repair. A failed edit without a successor drains the dispatcher. |
| Unknown turn outcome or interrupted checks | An `uncertain` outcome ends repair authorization. Reconcile the chat, files and processes first. Follow [manual recovery](parallel.md#recover-without-replay). `retry-checks` reruns an interrupted batch on a saved snapshot after confirmation. It never opens a repair chat. |

After review, set `$passedAttempt` to the specific passing attempt ID. Use a new branch name. Integration reruns the combined checks and creates a local branch only on success. Independent [acceptance](handoff.md) remains separate.

~~~powershell
& $python -I -B $worker --db $db integrate --branch parser-qa --attempt $passedAttempt --cpu-percent 40 --memory-mib 2048
& $python -I -B $worker --db $db integration --branch parser-qa
~~~

## Read a duration forecast

~~~powershell
& $python -I -B $worker --db $db forecast
~~~

This read-only command uses only the selected ledger. `queued` estimates pending turns and saved edits waiting for checks. Each entry in `groups` summarizes a kind of operation and includes a `next` estimate. These estimates describe **one operation**. Queue time, future repairs and integration time are outside the estimate. Forecasts do not change scheduling or resource limits.

Adaptive dispatch records the prediction at admission, before execution. Inspect `schedule.operations[].forecast` in `result` for the saved prediction, elapsed time and absolute error in seconds. FIFO runs and standalone checks add no adaptive timing records.

| Field | Interpretation |
|---|---|
| `basis`, `samples` | Reviews and edits use separate groups by model. When the catalog default is unknown at admission, the sample covers that turn kind across models. Test and build-test batches group by kind and profile names, counting repetitions and ignoring order, selectors and paths. |
| `estimate_seconds` | Median of up to 31 most recent successful matching durations available at prediction time. A completed edit and its later checks are separate observations. With no sample, `basis=cold_start` and the estimate is `null`. |
| `low_seconds`, `high_seconds` | Historical 25th and 75th percentiles once there are two samples. Future runs may fall outside this range. |
| `coverage` | `estimated / recorded`. Cold starts count as recorded. Older operations without saved forecasts can supply timing history but receive no retrospective score. |
| `mae_seconds` | Mean absolute difference between predicted and actual seconds across `scored` operations, including timed failures. With no scored operations it is `null`. Compare it with `median_absolute_error_seconds` and the sample size before planning around a deadline. |
