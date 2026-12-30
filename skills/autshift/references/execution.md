# Choose how to run a task and what source to include

The [dispatcher](dispatcher.md) defaults to `--execution orchestrated`, starts a separate App Server for each worker and appends no source files to a brief. Execution mode and process reuse are launch options. Source selection belongs to each submission.

These PowerShell examples target Windows. [Set up the queue](dispatcher.md) for dispatcher commands. The single edit cycle creates its own ledger. Set `$python` to an absolute Python 3.12+ executable path, `$worker` to the installed `scripts/dispatcher.py`, `$db` to the private ledger, `$repo` to the trusted checkout and `$codex` to the trusted executable. Replace the task names, attempt IDs and file paths with your own. Keep brief files outside the checkout. Follow [platform limits](limits.md) for execution on other systems.

## Run one independent task

For a queue with a single new review, attach the exact Python method and a few lines it uses.

~~~powershell
& $python -I -B $worker --db $db submit --cwd $repo --plan 1 --task parser --attempt p1 --prompt-file $brief --context-lines src/parser.py:3-6 --context-symbol src/parser.py:Parser.parse
& $python -I -B $worker --db $db serve --cwd $repo --codex $codex --jobs 1 --drain --execution auto --usage
& $python -I -B $worker --db $db result --attempt p1
~~~

Both `serve` and `start` accept `--execution`.

| Mode | Dispatch behavior |
|---|---|
| `orchestrated` | Use the regular queue and worker pool. This is the default. |
| `auto` | Run an eligible single task synchronously without a thread pool. Use regular dispatch when the conditions below do not hold or more jobs arrive during execution. |
| `direct` | Require the synchronous path. The dispatcher refuses an ineligible request. Jobs arriving during the turn stay queued for the next launch, with `exit_reason=pending` when work remains. |

The synchronous path requires `--drain --jobs 1` with FIFO and exactly one ready, independent task in a fresh chat. It supports a review or an approved edit. Dependencies, resumed chats, pauses and automatic repair series require regular dispatch. For priority overrides, separate check budgets, saved checks, disk or GPU requirements, select [adaptive dispatch](adaptive.md). Routing never enables `--adaptive` for you.

The same ledger, resource limits, worker restrictions and verification rules apply. Edits still need `--allow-edits`, a clean Git base, a validated snapshot and the approved checks. Review and [integration](parallel.md) remain separate.

## Choose reasoning effort for one attempt

Use `--effort` on `submit`, `submit-edit` or `edit_cycle.py`. Choose the model independently with `--model` and an exact visible ID, or use the catalog default. AutShift checks the account's model catalog before opening or resuming the chat.

| Option | Behavior |
|---|---|
| Omitted | Leave the choice to the server. A resumed chat may retain its previous setting. |
| `--effort low`, `medium` or `high` | Require that exact level. The attempt stops if the catalog does not confirm support. |
| `--effort auto` | Estimate complexity locally, then request the closest supported level among the three. A tie favors the higher level. If none are available, omit the override from `turn/start`. |

The [local rules](../scripts/effort_policy.py) use the highest applicable tier. A small, bounded change starts at `low`. Multiple files, a parser change, a continuation or a first repair can raise it to `medium`. Security, concurrency, migration or a second repair can raise it to `high`. Other inputs include dependencies, check count and type, brief length and selected context size. Keyword matching uses the English or Russian brief and excludes attached source excerpts. A review without selected files has uncertain scope and starts at `medium`.

Automatic [repairs](recovery.md) inherit `auto` and reassess the new brief. A manual level applies only to its own attempt. Enabling `auto` grants no repair permission. `--execution auto` controls dispatch separately.

## Run independent unittest files

On `dispatcher.py check`, `submit-edit`, `integrate` or `edit_cycle.py`, set `--test-jobs` from 1 to 4. The default is 1. Values above 1 require every check to be a Python unittest file. Use them only when the files can run in any order in the same checkout without competing for ports, databases or output files. Mixed profiles require 1.

~~~powershell
& $python -I -B $worker check --cwd . --check tests/test_planning.py --check tests/test_scheduling.py --test-jobs 2 --cpu-percent 40 --memory-mib 1536 --timeout 120
~~~

Each file runs in a separate Python process. All files share one batch deadline. AutShift divides the batch CPU and memory budgets equally among the files launched together, rounding down to whole percentages and MiB. Each share must be at least 1% CPU and 1 MiB. In the example each process gets 20% CPU and 768 MiB on hosts enforcing [hard limits](limits.md). `--portable` provides no hard quotas.

AutShift evaluates results in input order and stops before the next group after a failure. An inconclusive result in the same group blocks automatic repair.

`--check-jobs` limits concurrent **batches** under [adaptive dispatch](adaptive.md). `--test-jobs` limits files **within a batch**. Automatic repairs and `retry-checks` keep the submitted value. `edit_cycle.py` also uses it for integration. A separate `integrate` defaults to 1 even when the submitted edits used more.

### Compare local check times

Run [local_checks.py](../../../benchmarks/local_checks.py) from the candidate AutShift source root. This example assumes a second trusted checkout at `../AutShift-baseline` on commit `fa5fba7`. Both runners test the same files in the candidate checkout. Keep both trees stable. These tests run with your permissions and require no Codex account.

~~~powershell
$baselineScripts = (Resolve-Path ../AutShift-baseline/skills/autshift/scripts).Path
$candidateScripts = (Resolve-Path ./skills/autshift/scripts).Path
& $python -I -B benchmarks/local_checks.py --baseline $baselineScripts --candidate $candidateScripts --cwd . --check tests/test_planning.py --check tests/test_scheduling.py --check tests/test_beads_adapter.py --check tests/test_server_start.py --pairs 5 --test-jobs 2 --cpu-percent 40 --memory-mib 1536 --timeout 120
~~~

On Linux add `--cgroup-root PATH` for hard quotas. For native macOS or Linux without hard quotas, add `--portable`. Five pairs alternate the order of the serial baseline and the candidate. A fresh Python process times `test_runner.run` for each sample, including the per-file processes. The comparison stops on failure, changed scripts or test files, or different per-file test or skip counts. Inspect `files` in input order and `runs` for raw seconds. A positive `reduction_percent` means lower elapsed time, calculated as `100 × (1 − candidate / baseline)` from `median_seconds`.

## Run one approved edit in one command

Use [edit_cycle.py](../scripts/edit_cycle.py) when the user approves one isolated edit, the exact checks and creation of a new local branch. Work from a clean, trusted Git checkout with the usual Codex ChatGPT sign-in. Tests run with your account permissions. If you need manual review before integration, use [separate steps](parallel.md).

Set `$newDb` to an unused filename in an existing private directory outside the checkout. Skip `shift.py init`. Set `$planFile` to the approved plan JSON and `$editBrief` to the UTF-8 brief. Select one task without dependencies or disk or GPU requirements. Supply the branch suffix only. This example creates `autshift/parser-check` on success.

~~~powershell
$cycle = Join-Path (Split-Path -Parent $worker) 'edit_cycle.py'
& $python -I -B $cycle --db $newDb --plan-file $planFile --task parsing --attempt e1 --cwd $repo --codex $codex --allow-edits --branch parser-check --prompt-file $editBrief --allow-file src/parser.py --check tests/test_parser.py --check tests/test_tokens.py --effort auto --test-jobs 2 --usage
~~~

One Python coordinator replaces five CLI launches (`init`, `submit-edit`, `serve`, `result` and `integrate`). The App Server runs separately. Each unittest file still runs in its own process, first in the worker checkout and again in a fresh integration worktree. The command never retries, starts a repair chat, switches your checkout or pushes. A control request during the turn, a shutdown before integration or a timeout prevents automatic promotion.

Within one run the coordinator reuses separate SQLite connections for reads and writes. Each ledger operation still has its own short transaction. The coordinator closes the connections before releasing the lock.

The coordinator checks current files and `HEAD` on every inspection. It verifies the source revision again immediately before creating the integration worktree. The following rules apply within a single cycle.

- After Git reports a clean main checkout and `git ls-tree -rt` supplies the manifest, the coordinator can repeat the inspection in process. This is limited to 128 files, 32 subdirectories and 1 MiB of file contents in total. Each check walks the checkout again, matching paths, executable bits and Git blob IDs. It verifies `HEAD`, the index and the configuration before and after the walk. Extra paths (including ignored files), `.gitattributes`, links and unconfirmed matches fall back to Git. Git still checks the worker and integration worktrees and runs `status` on the source before publishing the branch.
- In an ordinary SHA-1 repository, the coordinator can verify a small loose object by checking its compressed stream, type, length and full object ID. Both the compressed and inflated limits are 64 KiB. Source inspections reread the commit and all trees. Parent checks use the same reader for a single commit. Malformed objects stop the operation. Packed, large and unsupported objects and batches of commits still go through Git.

- For standard Git layouts, the coordinator can reuse a local configuration check when there are no included settings and the file contents match byte for byte.
- With a verified standard configuration and no checkout settings, each detached checkout can use up to four available CPUs for [parallel checkout](https://git-scm.com/docs/git-config#Documentation/git-config.txt-checkoutworkers) starting at 1024 files. The settings apply only to `git worktree add`. For a standard system install of Git for Windows 2.40+, the coordinator can [invoke Git directly](https://gitforwindows.org/git-wrapper.html#avoiding-the-git-wrapper) after checking the launcher and executable paths. On Windows the cap rises to eight workers for trees of at least 4096 files, still bounded by the available CPUs.
- The coordinator compares the bytes of the index and verified configuration separately for up to three checkouts per cycle. For linked checkouts or indexes with more than 128 entries it can verify visibility directly from a self-contained [Git v2 index](https://git-scm.com/docs/gitformat-index) with SHA-1 up to 4 MiB. It checks the checksum, paths, modes, stages and flags. Unsupported formats, split or sparse indexes, special flags and unverified configurations go through Git. A change during inspection aborts the operation. On Windows, for such large indexes without a local `core.fscache` setting, Git can read metadata by directory within a single invocation. No status results are shared between invocations.
- On Windows, when taking a snapshot of at least 1024 tracked files, the coordinator checks files in batches of up to 64 paths with up to four threads, bounded by the available CPUs. At most two batches per thread can be pending. Each directory is checked for redirection before descent. An error in any batch stops the snapshot before `git diff` or `git add`. For a verified linked checkout with more than 128 tracked files and no local override, each command can use `core.fscache` during that invocation.
- On Windows, immediately after a parallel checkout of at least 1024 files on a local path, the coordinator can prefetch files whose modification times in seconds are at least as recent as the index. Git may need their contents for [racy timestamp checks](https://git-scm.com/docs/racy-git). Index paths, modes and object IDs must match the validated tree exactly. With at least 64 qualifying paths, up to eight threads read at most 4 KiB each from up to 4096 ordinary files no larger than 64 KiB. Links and offline files are skipped. This applies only to new worker and integration checkouts. It leaves Git metadata and timestamps alone. The full Git status, index, path and detached HEAD checks are mandatory even if prefetch fails.
- Before staging a worker edit, the coordinator reads the verified worker’s index afresh and compares modes, paths and object IDs against the base tree. It falls back to `git ls-files` when direct parsing is unavailable. The directory walk still checks ignored files, links and nested repositories. Only manifests of immutable Git objects can be reused, keyed by checkout and full object ID.
- The coordinator reads `HEAD` again after `git status` and index inspection. The first `git rev-parse` verifies the checkout root and object type. In the same checkout, later inspections can skip that process only when the configuration, `HEAD`, simple local ref or detached ID, `packed-refs` and loose commit bytes match exactly. The loose commit and `packed-refs` are each limited to 64 KiB. Packed commits or refs, ambiguous names and unsupported formats go through Git.
- When creating a linked checkout and before publishing a branch, `git rev-parse` confirms the root, common and administrative Git directories, commit and detached `HEAD`. Between these steps the coordinator can confirm a dirty worker’s identity by rechecking those verified inputs and both worktree pointers. File changes are checked separately.
- For a verified main checkout with ordinary file refs, the coordinator checks the exact branch name on disk if `packed-refs` is absent or contains only the recognized empty header. Otherwise it uses `git show-ref --exists` or the compatibility check on older Git versions. This check does not reserve the name. A single `git update-ref` transaction still verifies the source `HEAD` and creates a new branch.

Automatic integration rejects overlap between `--allow-file` and the explicit input paths of approved check profiles. To change a test or a build manifest, use separate steps and review the changes before integration. Other edited files can still influence tests indirectly.

Keep the JSON private. `result` records the attempt before integration, `service` records the dispatcher exit and `integration` is null if skipped. Exit code 0 requires `integration.stage` to be `integrated`. Inspect `timing_ms` for the three stages. Independent acceptance remains a separate step.

If the command fails or its reply is lost, inspect the original ledger before starting any more work. Read the receipt if integration started.

~~~powershell
& $python -I -B $worker --db $newDb status
& $python -I -B $worker --db $newDb result --attempt e1
& $python -I -B $worker --db $newDb integration --branch parser-check
~~~

Only for an unfinished integration after the coordinator stops, run `& $python -I -B $worker --db $newDb recover-integration --branch parser-check`. This reconciles the receipt with the existing Git ref without repeating the write.

### Measure coordinator overhead offline

Run the [benchmark](../../../benchmarks/edit_cycle.py) from the source repository root. Point `$baselineScripts` and `$candidateScripts` at trusted `skills/autshift/scripts` directories and `$lab` at a private temporary directory. The benchmark simulates the model, uses real Git and creates a fresh repository and ledger for every run. On POSIX it uses `--portable`.

To compare two versions of `edit_cycle.py` in the same mode, run a paired series. The benchmark automatically alternates which version runs first.

~~~powershell
& $python -I -B benchmarks/edit_cycle.py --mode combined --baseline $baselineScripts --candidate $candidateScripts --lab $lab --pairs 5
~~~

The benchmark verifies the base commit, final Git tree, file contents in both worktrees and the results of all four unittest launches. It stops if the scripts change during the series. The JSON includes individual `runs`, a `median` for each numeric metric and the `reduction_percent` for metrics with a nonzero baseline median. A negative percentage means the metric increased.

Add `--files 4096` for 4096 tracked files, including the edited file and two tests. The supported range is 3 to 16,384. Each run’s `targeted_seconds` sums creation and validation of both worktrees (`checkout_seconds`), the edit snapshot (`snapshot_seconds`) and separate source inspections (`source_seconds`). Nested checks count once. See `git_seconds_by_command` for time per subcommand. Git’s own child processes contribute to elapsed time but do not count as direct launches.

`linked_seconds` measures both initial validations immediately after checkout, including any prefetch (`linked_checks` must equal 2). It is part of `checkout_seconds`. The second checkout and validation also contribute to `integration_seconds`. The fields `source_status_seconds` and `linked_status_seconds` split time spent in all `git status` calls across the entire cycle by checkout type.

`snapshot_git_calls` and `snapshot_git_seconds` count and time direct Git invocations within the snapshot. See `snapshot_git_seconds_by_command` for the breakdown. `non_checkout_seconds` subtracts both checkouts with their initial validations and both test batches from the total. Use `wall_seconds` to compare all work without the model, including checkout and testing.

- `git_calls` counts direct Git launches from Python during the cycle. Each run's `git_by_command` groups them by subcommand without paths or arguments. Unknown names count toward `other`. The counts must sum to `git_calls`.
- `git_seconds` sums the time spent in synchronous Git calls, including process startup, waiting and output collection. This time is already included in the stage and cycle durations.
- `wall_seconds` includes coordinator startup. Fixture setup and result verification happen outside the timed interval.
- `prepare_seconds`, `edit_and_check_seconds` and `integration_seconds` measure the stages inside the coordinator.
- `checks_seconds` measures both test batches together. `outside_checks_seconds` is total time minus those checks.

To isolate the effect of combining commands, use the same scripts for both modes.

~~~powershell
& $python -I -B benchmarks/edit_cycle.py --mode separate --scripts $baselineScripts --lab $lab --runs 1
& $python -I -B benchmarks/edit_cycle.py --mode combined --scripts $candidateScripts --lab $lab --runs 1
~~~

For manual comparisons, alternate the order across pairs. Compare `runs[].tree`, `edit_checks` and `integration_checks` first. Expect `python_cli` to change from five to one and `python_tests` to stay at four. Compare `git_calls`, `python_supervisors` and `wall_seconds` separately.

## Run consecutive independent reviews

Queue both reviews before starting the dispatcher. Use a single slot and the same trusted project and account throughout.

~~~powershell
& $python -I -B $worker --db $db submit --cwd $repo --plan 1 --task format --attempt f1 --prompt-file $formatBrief --context-file docs/format.md
& $python -I -B $worker --db $db submit --cwd $repo --plan 1 --task validation --attempt v1 --prompt-file $validationBrief --context-lines src/validate.py:12-30
& $python -I -B $worker --db $db start --cwd $repo --codex $codex --jobs 1 --reuse-process --drain --usage
& $python -I -B $worker --db $db status
~~~

`--reuse-process` allows up to eight consecutive fresh read-only reviews on a compatible App Server during one dispatcher session. Each review gets its own `thread/start` and turn. The server must confirm a clean, idle, completed review with no steering or interruption. The dispatcher rechecks the account and MCP configuration before reuse.

The dispatcher retires the process before edits, local checks, idle waiting, incompatible work or service exit. A changed executable, directory identity, CPU affinity or budget can prevent reuse. The flag requires `--jobs 1` and is incompatible with `--cgroup-root`. For hard Linux quotas keep `--cgroup-root` and use separate processes. Separate chats can share process memory, so keep unrelated trust domains in separate sessions.

An inconclusive operation never causes an automatic replay of `turn/start`. Inspect `status`, the affected attempt and its chat before [recovery](recovery.md). A [repair](recovery.md#follow-the-attempts) after a confirmed test failure is a new assignment.

The [live AutShift check](../../../tests/live_reuse.py) asks two chats to review validation functions. It verifies answers, PID, process label, launches, distinct chats and smaller messages. The Windows example runs from the repository root and requires a new private directory and ChatGPT sign-in. It sends two source excerpts and consumes account quota.

~~~powershell
& $python -I -B tests/live_reuse.py --live --lab $newPrivateFolder --codex $codex
~~~

If the ChatGPT profile cannot be matched between reviews, the dispatcher prevents reuse. The server and its descendants may survive until server shutdown. Keep reuse off when you need separate process trees.

## Compare App Server startup

Before launching a worker, AutShift looks for MCP server names in `config.toml` under an absolute `CODEX_HOME` or, if unset, `~/.codex`. It uses safe names as hints to disable those servers on the command line. Names may be visible in process arguments. AutShift does not copy configuration values into those arguments.

Each worker still checks the ChatGPT sign-in and reads the effective configuration for its working directory via `config/read`. If more enabled servers appear, AutShift can restart once with extra names and repeat the checks. The chat stays closed if isolation cannot be confirmed. The client also asks compatible servers to omit incremental display updates. It keeps final turn verification, usage notifications, steering and interruption.

Run [server_start.py](../../../benchmarks/server_start.py) from the source repository root with two trusted `skills/autshift/scripts` directories and the exact visible model ID in `$model`. Both versions must report process launches. This uses a real signed-in Codex and may contact the service. It opens no chat and sends no turn.

~~~powershell
& $python -I -B benchmarks/server_start.py --baseline $baselineScripts --candidate $candidateScripts --codex $codex --cwd $repo --model $model --pairs 5 --cpu-percent 40 --memory-mib 1536
~~~

Each pair alternates which version runs first. Every sample starts a fresh worker without clearing system or profile caches. Compare `launches`, `start_seconds` through model selection, `close_seconds` for graceful shutdown and `total_seconds` in `runs` and `median`. On Linux add `--cgroup-root PATH` for hard limits. On native macOS or Linux without hard limits explicitly select `--portable`.

## Select context for a review or edit

These options are repeatable on `submit`, `submit-edit` and `edit_cycle.py`. Paths are exact, relative to `--cwd`, with forward slashes. Review the selected content before submission. The dispatcher appends it to the brief as data with source labels. The worker can still read other files permitted by its sandbox.

| Selector | Source included |
|---|---|
| `--context-file PATH` | The whole text file unless a more specific selection names that same file. |
| `--context-lines PATH:START-END` | One-based inclusive lines. Use `12-12` for line 12. |
| `--context-symbol PATH:SYMBOL` | An exact function, async function or class in `.py` or `.pyi`, including decorators. Use qualified names such as `Parser.parse`. The dispatcher parses definitions without importing the module. Missing or ambiguous names fail. |

Ranges and definitions in the same file are combined. Adjacent and overlapping ranges merge. A whole-file selector for that path does not widen the selection. Include imports, constants or helpers explicitly when the answer depends on them.

The limit is 64 selectors across 16 files, up to 1 MiB per file and 4 MiB of source in total, even for small excerpts. The UTF-8 brief and labeled appendix together must fit in 64 KiB. Use ordinary, nonempty UTF-8 files in a stable checkout. Links, hidden paths, binary content and some patterns associated with credentials or hidden text are rejected. The filters cannot detect every secret. Submit only material approved for the local queue and the model.

For an edit, `--compact` shortens the dispatcher's instructions around the brief. The task text, editable paths, checks and enforcement stay in place. Selecting a file as context does not grant permission to edit it. The appendix reflects the checkout at submission. An automatic repair starts from the saved snapshot with the repair brief or original task text, without replaying the old appendix.

~~~powershell
& $python -I -B $worker --db $db submit-edit --cwd $repo --plan 1 --task parsing --attempt e1 --prompt-file $editBrief --allow-file src/parser.py --check tests/test_parser.py --context-symbol src/parser.py:Parser.parse --compact
& $python -I -B $worker --db $db serve --cwd $repo --codex $codex --jobs 1 --drain --allow-edits --execution auto
~~~

## Inspect the attempt

Read the `execution` object returned by `result --attempt ID`. Submission can return `context` counts before a worker starts. The dispatcher records the planned message at launch, before calling `turn/start`. A byte count alone cannot confirm delivery. Check the turn outcome and any `edit.checks` separately.

| Fields | Meaning |
|---|---|
| `route`, `reason` | The selected path and why, such as `direct` with `single_task` or `orchestrated` with `batch`. |
| `reused`, `process_id`, `launches` | Whether an existing server handled this attempt, its opaque identifier and the number of process launches. Reuse counts as zero launches. A restart to disable MCP servers counts as an additional launch. The identifier is separate from the OS `pid`. |
| `effort` | The submitted option. A schema 3 edit queue keeps `execution.effort` as `"auto"` even after selecting a level. |
| `effort_decision` | For automatic selection, `preferred` is the recommendation, `signals` lists the reasons and `selected` is the requested level. `resolution` is `matched`, `nearest_supported` or `server_default`. The last leaves `selected` as `null` and the effective level unknown. |
| `test_jobs` | Configured file concurrency when greater than 1. |
| `sent_bytes`, `full_bytes`, `compact` | UTF-8 size of the prepared task message including any edit instructions, its size with full files and standard instructions, and whether the shorter edit instructions were selected. |
| `context` | Counts of files and merged ranges, the original brief, source and selected byte counts, and the size of the labeled appendix. Without a selection this field can be `null`. |

`context.before_bytes` measures the brief with those files included in full. `after_bytes` measures the brief with the actual selection. Both exclude the edit instructions. Their difference, `saved_bytes`, can be negative when many small ranges require extra labels. These byte counts exclude other model context. For token counts, opt in with `--usage` and inspect `schedule.usage` when available.

### Read the worker timings

In `result --attempt ID`, `execution.timing_ms` measures the worker stages in milliseconds. It excludes local tests. The top-level `timing_ms` from `edit_cycle.py` covers the wider cycle, including checks and integration.

| Stage | What the interval includes |
|---|---|
| `worktree` | Preparing the edit checkout before acquiring a worker. |
| `startup` | Acquiring the worker process and checking the model. |
| `thread` | Opening or resuming the chat and recording it before sending the turn. |
| `turn` | Calling `start` through confirmation by `wait`. |
| `close` | Recording available usage and releasing the worker, which may remain available for reuse. |
