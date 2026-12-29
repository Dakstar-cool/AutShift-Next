# Parallel edits and integration

Use this workflow for an approved code change in a trusted, clean local Git checkout. It extends the [dispatcher](dispatcher.md) and [ledger](ledger.md). One worker gets one new Codex thread, one detached worktree and one test batch. The original checkout stays on its current branch. Integration creates a separate local branch after a second test run.

## Decide whether to run

- Use a dedicated checkout, local storage, Python 3.12+, Git, trusted Codex and ChatGPT sign-in. These PowerShell examples use Windows. For Linux and macOS see [portable mode](portable.md). Make sure the account permits the number of concurrent turns. The normal account allowance applies.
- Review each brief and file list. The edit worker requests workspace write access in its own directory, disables sandbox network access and declines approval requests. The file list controls which changes the coordinator can snapshot. It does **not** prevent the worker from changing another file inside that worktree.
- Approve test execution explicitly. The coordinator runs the selected builds and tests, including any approved changes to them and the code they import, with **your local user privileges**. The Windows job restricts CPU, committed memory and lifetime. It does not sandbox files, network access or credentials. Use only trusted code and a suitable isolated account or machine. Git worktrees share repository metadata. Keep other writers away.
- Keep the skill installation, private database, brief files and evidence outside the target checkout. Use a short path with space for one checkout per attempt and one per integration. Do not copy a live ledger or use directory links. Stop an older dispatcher and back up the idle database. The first `submit-edit`, `--allow-edits` or `--jobs` above 1 upgrades the ledger to schema 3. Read-only single-slot use still works with schema 2.
- Use ordinary files. The Git adapter rejects symlinks, submodules, custom merge drivers, configured content filters, hidden index entries and unsafe paths. The snapshot also rejects extra untracked files, even ignored ones. Keep build artifacts outside the checkout.
- Review-only work still uses `submit`. To run several independent reviews use `--jobs 2` without `--allow-edits`. An editing chat cannot be resumed or attached as a read-only worker. A new edit requires its own attempt and worktree.

## Queue the work

Run trusted scripts with `uv run --offline --python 3.12 python -I -B`. Use absolute paths. In this example `$worker` points to the installed `scripts/dispatcher.py`, `$db` is a private ledger initialized by `shift.py init` and `$repo` is the clean target checkout. The approved plan has independent tasks `parser` and `metrics`. Adapt IDs, brief files, editable files and test paths to your project.

~~~powershell
uv run --offline --python 3.12 python -I -B $worker --db $db submit-edit --cwd $repo --plan 1 --task parser --attempt p1 --prompt-file $parserBrief --allow-file src/parser.py --allow-file tests/test_parser.py --test tests/test_parser.py
uv run --offline --python 3.12 python -I -B $worker --db $db submit-edit --cwd $repo --plan 1 --task metrics --attempt m1 --prompt-file $metricsBrief --allow-file src/metrics.py --allow-file tests/test_metrics.py --test tests/test_metrics.py
~~~

Each submission pins the current clean HEAD and checks prerequisites on that commit. Relative paths use forward slashes. Repeat `--allow-file` up to 64 times. Select a [check profile](portable.md) using `--check` or keep the legacy `--test tests/test_name.py` syntax. Test files can be outside the editable list. There must be 1–16 distinct checks per batch, including the combined batch. The coordinator accepts a visible `--model` or uses the account catalog default.

## Start and observe

~~~powershell
uv run --offline --python 3.12 python -I -B $worker --db $db start --cwd $repo --codex $codex --allow-edits --jobs 2 --cpu-percent 40 --memory-mib 2048 --timeout 300 --idle 15
uv run --offline --python 3.12 python -I -B $worker --db $db status
uv run --offline --python 3.12 python -I -B $worker --db $db result --attempt p1
uv run --offline --python 3.12 python -I -B $worker --db $db result --attempt m1
~~~

`start` launches Python directly in the background. `serve` runs in the current console. The default is one slot. Choose 1–8 slots. CPU and memory are totals divided equally among all configured slots, rounded down, even when some slots are idle. Here each slot receives 20% CPU and 1024 MiB. A slot runs its Codex process tree and then its test processes under the same Windows caps. The dispatcher and its Git bookkeeping run outside those jobs. A slot remains occupied through testing. The turn and the test batch each have their own timeout.

A successful turn is only the first step. AutShift verifies the worktree identity, detached HEAD, index and actual changes. The worker must leave unstaged, nonempty changes. A validated snapshot is committed locally and recorded before the coordinator runs the tests. Each profile must include a passing case. Failing, empty, missing or entirely skipped files stop promotion. The dispatcher drains on a failed check. Existing active peers may finish.

Inspect `edit.stage`, `edit.error`, `edit.snapshot`, `edit.files` and `edit.checks`. A completed chat with a rejected patch is ineligible for integration. Inspect the snapshot diff and confirm the tests exercise the requested behavior. Use `shutdown` to drain active jobs and keep pending work queued. Wait for `status.active` to become false before integrating.

## Combine selected attempts

~~~powershell
uv run --offline --python 3.12 python -I -B $worker --db $db integrate --branch qa --attempt p1 --attempt m1 --test tests/test_contract.py --cpu-percent 40 --memory-mib 2048 --timeout 300
uv run --offline --python 3.12 python -I -B $worker --db $db integration --branch qa
git -C $repo diff HEAD autshift/qa
~~~

Omit the extra `--test` if no additional contract suite is needed. The mandatory test lists are always combined and deduplicated. Use 1–16 distinct current, passed attempts with one clean base. A branch suffix may contain 1–64 ASCII letters, digits, underscores or hyphens.

The coordinator applies each snapshot in argument order in a fresh [Git worktree](https://git-scm.com/docs/git-worktree) using [cherry-pick without committing](https://git-scm.com/docs/git-cherry-pick). It commits the combined tree once, runs the test union, rechecks the candidate and then verifies the source HEAD and creates the missing branch in one local [ref transaction](https://git-scm.com/docs/git-update-ref). A conflict, dirty checkout or failing test prevents promotion. The command never updates an existing branch, pushes or switches your checkout. Inspect the receipt. An unsuccessful integration returns exit code 1.

Use `shift.py accept` with independent evidence for the tested integration commit. If a later revision includes it, supply `--git` with the clean descendant checkout and fresh evidence for that revision. The coordinator verifies ancestry. A worker answer or test exit alone cannot approve a release.

## Recover without replay

| Observation | Action |
|---|---|
| An active turn needs steering or cancellation | Use `steer` or `interrupt` with the exact attempt. After the turn ends, local tests run until completion or timeout. |
| The dispatcher stopped while `edit.stage` was `checking` and a snapshot exists | Confirm old processes stopped. Run `retry-checks --attempt p1 --stopped`. The saved commit and source must still match. Only tests are repeated. |
| Other interrupted dispatch with uncertain effects | Inspect the worktree and chat. Once confirmed stopped, use `recover --attempt p1 --stopped` for each unresolved job. Start a fresh attempt if needed. |
| A finished edit failed a check | Inspect the retained worktree and failure reason. Confirm the old writer stopped, use `shift.py stop --attempt p1 --stopped` and submit a new attempt. |
| `pending_integrations` remains after a crash | When the service lock is free, run `recover-integration --branch qa`. It checks the intended commit against the actual ref. It never writes the ref again. |
| Integration failed | Inspect the isolated candidate, reconcile any conflicts, fix the affected attempts and rerun with a fresh branch name. Existing worktrees and failed receipts remain available. |

Keep snapshots and logs until reviewed. After preserving required changes, inspect `git worktree list` and use `git worktree remove` on individual clean, retired worktrees. Never force-remove unfinished work.
