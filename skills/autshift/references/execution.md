# Choose how to run a task and what source to include

The [dispatcher](dispatcher.md) defaults to `--execution orchestrated`, starts a separate App Server for each worker and appends no source files to a brief. Execution mode and process reuse are launch options. Source selection belongs to each submission.

Use the PowerShell examples on Windows after [setting up the queue](dispatcher.md). Set `$python` to an absolute Python 3.12+ executable path, `$worker` to the installed `scripts/dispatcher.py`, `$db` to the private ledger, `$repo` to the trusted checkout and `$codex` to the trusted executable. Replace the task names, attempt IDs and file paths with your own. Keep brief files outside the checkout. Follow [platform limits](limits.md) for execution on other systems.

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

## Select context for a review or edit

These options are repeatable on `submit` and `submit-edit`. Paths are exact, relative to `--cwd`, with forward slashes. Review the selected content before submission. The dispatcher appends it to the brief as data with source labels. The worker can still read other files permitted by its sandbox.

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
| `sent_bytes`, `full_bytes`, `compact` | UTF-8 size of the prepared task message including any edit instructions, its size with full files and standard instructions, and whether the shorter edit instructions were selected. |
| `context` | Counts of files and merged ranges, the original brief, source and selected byte counts, and the size of the labeled appendix. Without a selection this field can be `null`. |

`context.before_bytes` measures the brief with those files included in full. `after_bytes` measures the brief with the actual selection. Both exclude the edit instructions. Their difference, `saved_bytes`, can be negative when many small ranges require extra labels. These byte counts exclude other model context. For token counts, opt in with `--usage` and inspect `schedule.usage` when available.
