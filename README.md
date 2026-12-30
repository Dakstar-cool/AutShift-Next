<p align="center">
  <img src="assets/readme/autshift.svg" width="84" height="84" alt="AutShift — a crescent moon on the Shift key">
</p>
<h1 align="center">AutShift Next</h1>
<p align="center"><strong>Human &amp; AI Development Orchestration</strong></p>
<p align="center"><strong>English</strong> · <a href="./README.ru.md" lang="ru">Русский</a></p>

AutShift coordinates development in Codex from a plan you approve. It assigns independent work, keeps track of unfinished tasks and helps you review the integrated result. Use it for an overnight shift or a handoff during the day.

This development fork of [AutShift](https://github.com/Dakstar-cool/AutShift) preserves the original Git history. Its local coordinator keeps assignments in SQLite and checks evidence against a specific build. On Windows, Linux and macOS, independent Codex chats can edit separate Git worktrees, run their assigned tests and contribute to a locally tested integration branch.

[Local workflow](#run-a-local-shift) · [Process limits](skills/autshift/references/limits.md) · [Execution and context](skills/autshift/references/execution.md) · [Adaptive dispatch](skills/autshift/references/adaptive.md) · [Repairs and forecasts](skills/autshift/references/recovery.md) · [Parallel edits](skills/autshift/references/parallel.md) · [Background workers](skills/autshift/references/dispatcher.md) · [Research (Russian)](docs/research/next/README.md) · [Apache-2.0](LICENSE)

Use [shift profiles](skills/autshift/references/shift-profiles.md) to check host capacity and shared Codex limits before opening a chat. Choose `night`, `autonomous` or `hybrid` to leave room for other work. Coordinate multiple queues, reduce CPU when the user returns and view resource forecasts in the [offline dashboard](skills/autshift/references/shift-profiles.md#forecasts-and-dashboard).

The [comparison harness](benchmarks/shift_trials.py) runs the three profiles and sequential Codex on a fixed Python task set. It checks each result against held-out cases, rotates run order and reports paired changes. [Trial instructions in Russian](docs/trials.ru.md) cover the private corpus format, quotas and interpretation. Hosted CI uses synthetic tasks and simulated turns.

## Install with one command

Copy this line and send it **in a Codex chat**.

```text
$skill-installer https://github.com/Dakstar-cool/AutShift-Next/tree/main/skills/autshift
```

Once installation succeeds, you can use `$autshift` in your next message. Installation alone won't start a shift.

Both editions use the skill name `autshift`. If you already have the original installed, try the commands below from a checkout before replacing your installed copy.

<details>
<summary>Install manually or with PowerShell</summary>

Copy the entire [`skills/autshift`](skills/autshift) folder into your Codex skills directory. The default path to the skill file is `~/.codex/skills/autshift/SKILL.md`. If you've set `CODEX_HOME`, use it in place of `~/.codex`.

The PowerShell commands below require Git.

```powershell
git clone --depth 1 https://github.com/Dakstar-cool/AutShift-Next.git
if ($LASTEXITCODE -ne 0) { throw 'Could not clone AutShift' }
$homeDir = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$skills = Join-Path $homeDir 'skills'
$target = Join-Path $skills 'autshift'
if (Test-Path -LiteralPath $target) { throw 'AutShift is already installed' }
New-Item -ItemType Directory -Force -Path $skills | Out-Null
Copy-Item -LiteralPath './AutShift-Next/skills/autshift' -Destination $target -Recurse
```

</details>

## Your first shift

Open your project in Codex. If you've already agreed on a plan in the chat or in a project file, send a short message in your language.

```text
$autshift Report at 06:00 UTC+3.
```

AutShift asks questions and sends reports in the language of your request. Sending `$autshift` on its own keeps the conversation's language. You can also ask for replies in a different language.

If there's no plan, AutShift offers to draft one and waits for your approval. If you send `$autshift` without a report time, the coordinator asks when you'd like an update and starts work on the approved plan while you decide.

**Example morning report**

> As of 06:00, three of five import scenarios have passed. Uploading the same file twice no longer creates duplicates. The cancellation test is running, and recovery after a lost connection still needs testing. Work continues.

After the report, work continues until the plan is complete, subject to your limits. To stop at a specific time, give a separate deadline.

## Control the shift

| Goal | Message to send in Codex |
|---|---|
| Run the current plan | `$autshift` |
| Limit parallel work | `$autshift Use at most three chats. Don't push.` |
| Set a stop time | `$autshift Report at 06:00 UTC+3. Stop by 08:00 UTC+3.` |
| Get a plan only | `$autshift Draft a plan and wait for my approval.` |

### How AutShift assigns work

The coordinator keeps related changes with one worker and chooses a model and reasoning level for each independent task. It considers available Codex usage limits, CPU load, memory, and free disk space. For example, while a build occupies the test environment, another chat can review code in an existing checkout.

Features depend on your Codex environment. If separate chats are unavailable, work can continue in the current chat. Timed reports require a scheduler. AutShift follows project rules and respects the permissions you've granted. Publishing or changing production services requires explicit permission.

## Run a local shift

Use Python 3.12+ with SQLite. The core needs no external Python packages or background server. Run this offline scenario from the repository root to try the workflow in a temporary directory.

```sh
uv run --offline python -I -B tests/test_shift_flow.py -v
```

Two processes compete for one task. The winning attempt fails, the coordinator reconciles it, and a human takes over. The scenario verifies the goal on one build and checks that a different build still needs evidence. Inputs are synthetic and no model is called.

| What you need | Start here |
|---|---|
| Record work, transfer ownership or resume after closing a chat | [Step-by-step ledger example](skills/autshift/references/ledger.md) |
| Turn a compatible local Beads export into a draft for review | [Beads JSONL importer](docs/integrations/beads.md) |
| Prioritize the release path and assess a batch using a fresh resource snapshot | [Planning and resource estimates](docs/integrations/planning.md) |
| Import a saved Codex App Server notification or identify a clean Git commit | [Codex and Git checks](docs/integrations/codex-git.md) |

Keep the database and trusted evidence outside the worker's write scope. The ledger records actions you take. Its recommendations do not start jobs, reserve hardware or stop processes. For one-off work you can use the checker below without creating a database.

## Builds and tests across platforms

Use [check profiles](skills/autshift/references/portable.md) for Python (unittest and pytest), JavaScript (Node.js), Java and Kotlin (Gradle), C and C++ (CMake and CTest), Go and Rust (Cargo). Run one or more checks without a ledger or a Codex account. This example tests AutShift Next from the repository root in Windows.

~~~powershell
uv run --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --cwd . --check unittest:tests/test_verify.py
~~~

For independent Python unittest files, repeat `--check` and add `--test-jobs 2` to run up to two files at once. Each file has its own process. The batch shares one deadline and splits its CPU and memory budget. The default is 1, the maximum is 4. See [parallel checks and the local benchmark](skills/autshift/references/execution.md#run-independent-unittest-files).

Choose the [process limits](skills/autshift/references/limits.md) for each `check`, `start`, `serve`, `integrate` or `retry-checks` command.

| Execution host | How to run | CPU and memory |
|---|---|---|
| Windows | No additional flag | A verified Job Object enforces both limits |
| Linux | `--cgroup-root PATH` with an existing delegated cgroup v2 domain | Hard limits across each process tree. CPU percentages use the CPUs allowed by the dispatcher's affinity mask |
| Mac with a Linux guest | Use [mac_guest.py](skills/autshift/scripts/mac_guest.py) with a running Lima VM and `--systemd-user` or a guest `--cgroup-root PATH` | Linux enforces both limits inside the guest. The Mac host and hypervisor remain outside those quotas |
| Native macOS or Linux | Explicit `--portable` | No hard CPU or memory quota. Cleanup covers the original process group. Linux also attempts CPU affinity |

With `--cgroup-root`, a short-lived process verifies that the dispatcher can place a worker under the requested controls. The launcher checks each actual worker before allowing it to run. Failure blocks the launch without switching to portable mode. Inspect `limit_mode` and `hard_limits` in the JSON output.

## Parallel development

Follow the [PowerShell walkthrough](skills/autshift/references/parallel.md) to queue approved edits with exact file lists and required `--check` profiles. Use `--allow-edits --jobs 2` for two workers. By default, the dispatcher divides the CPU and memory budgets across the configured slots, checks the changes and runs tests in each worker's worktree. The `integrate` command retests the combined result before creating a new local `autshift/` branch. Your checkout stays on its original commit.

Use [adaptive dispatch](skills/autshift/references/adaptive.md) with `--adaptive --check-jobs 1` to queue checks separately and run one batch at a time while other slots remain available for edits or reviews. This mode requires `psutil`. You can pause the next operation and resume it from the saved snapshot.

To authorize [one repair after a confirmed test failure](skills/autshift/references/recovery.md), add `--max-repairs 1` to `submit-edit` and keep checks outside the editable files. The default is zero. Each repair opens a new chat on a fresh worktree with the previous changes. Review `repair.latest` before selecting an attempt for integration.

Use `start --drain` or `serve --drain` to exit as soon as the [batch finishes](skills/autshift/references/recovery.md#finish-a-finite-batch). Paused or deferred work still uses `--idle`. The [offline benchmark](benchmarks/dispatch_batch.py) measures local overhead without contacting Codex.

`dispatcher.py --db PATH forecast` estimates operation times from adaptive runs and reports measured errors. Development and repair use separate histories. Mark a manually assigned fix with `submit-edit --phase repair`. Automatic repairs already carry that label.

For one independent task, [run an approved edit in one command](skills/autshift/references/execution.md#run-one-approved-edit-in-one-command). `edit_cycle.py` uses a new private ledger and one Python coordinator for submission, editing, checks and integration. Authorize the edit, trusted tests and new local `autshift/NAME` branch explicitly. Each test file still runs in a separate process, first on the edit and again on the integration candidate. The command never pushes.

Within a cycle the coordinator reuses separate SQLite connections for reads and writes. For a small source checkout, it can recheck every file against the Git tree in process and verify loose commits without launching `git cat-file`. Git still checks the worker and integration checkouts and runs `status` on the source before publication. [Compare two versions offline](skills/autshift/references/execution.md#measure-coordinator-overhead-offline) to see Git launches by subcommand, time spent in Git, integration time and total time for the same edit and tests.

For larger trees, Git can populate each detached worktree with up to four workers (up to eight on Windows for 4096 files or more). The coordinator can verify an ordinary v2 index in process and still walks every worker file before staging. Add `--files 4096` to the paired benchmark to time both checkouts, the snapshot and independent source inspections separately.

On Windows a fresh parallel checkout can read small, recently written files concurrently before Git checks the entire worktree. The paired benchmark includes this work in `linked_seconds` for both the worker and integration checkouts. On Windows, up to four threads check files in large trees before staging. Both `git diff` and `git add` wait for the full filesystem check.

**Use trusted code.** Local tests run with your account permissions, including access to files and the network. The file list controls which changes can be integrated. Back up your idle ledger before enabling edits, parallel slots or adaptive dispatch, which upgrade it to schema 3.

The [live trial](docs/parallel.ru.md) follows two chats fixing JSON number overflow and inconsistent GPU readings through to a [combined commit](https://github.com/Dakstar-cool/AutShift-Next/commit/489f6ce597322e66134ea7f0fb861287038fa9ac). The [Windows reproduction script](tests/live_parallel.py) requires a full local clone and explicit opt-in for real turns.

## Run background reviews

Use the [read-only workflow](skills/autshift/references/dispatcher.md) to submit a review. By default one slot processes turns through the native Codex App Server. You can steer an active turn, interrupt it or continue the latest completed review chat. A lost connection requires reconciliation before a retry. Completed answers still need independent review.

The [execution guide](skills/autshift/references/execution.md) shows how to attach selected files, lines or Python definitions to a brief. With `--execution auto --drain --jobs 1`, the dispatcher can run a single independent task synchronously. For consecutive read-only reviews, `--reuse-process` can keep one server while opening a new chat for each task. These options are off by default. Inspect `execution` in the attempt's `result`.

Add [`--effort auto`](skills/autshift/references/execution.md#choose-reasoning-effort-for-one-attempt) to `submit`, `submit-edit` or `edit_cycle.py` to choose reasoning effort from task complexity and model support. Inspect `execution.effort_decision` in `result` for the reasons and selected level. Explicit `low`, `medium` or `high` must be supported. Omit the option to leave the choice to the server.

Use `result` → `execution.timing_ms` to separate startup from the model turn. The [startup comparison](skills/autshift/references/execution.md#compare-app-server-startup) uses your signed-in Codex without opening a chat. MCP server names can appear in process arguments when AutShift disables them.

The default total budget is 25% CPU and 2048 MiB of memory. Worker turns require the normal ChatGPT sign-in in Codex on the execution host. For Lima, keep the login, checkout, tools and ledger in the same Linux guest. A single-slot FIFO review queue uses schema 2 or later. Timed reports are configured separately.

The opt-in [Windows review](tests/live_dispatch.py) sends two source reviews to Codex and interrupts a follow-up. The [Linux and macOS review](tests/live_posix.py) compares a Codex analysis of the scheduler against locally computed decisions. Both use a signed-in ChatGPT account. See the [Windows walkthrough in Russian](docs/dispatcher.ru.md).

## What CI checks

[Portable checks](.github/workflows/portable.yml) exercise fixtures, Git integration and the dispatcher across Windows, Linux and macOS. A separate [manually triggered workflow](.github/workflows/limits.yml) probes Linux throttling, aggregate memory pressure and cleanup. Optional jobs exercise the Lima guest or run a native Codex App Server turn with a local model. The latter uses a temporary profile without ChatGPT credentials. The [validation guide](skills/autshift/references/limits.md) explains the scope of each check.

## Verify a handoff

From the repository root, try the [sample assignment, report and evidence](examples/handoff) with Python and uv. The checker uses only the standard library. If you already have a trusted Python 3 interpreter, you can omit `uv run`.

```sh
uv run python -I -B skills/autshift/scripts/verify.py --plan examples/handoff/plan.json --report examples/handoff/report.json --evidence examples/handoff/evidence.json --candidate build-114
```

Both criteria pass for `build-114`. Change only the last argument to `build-115` and both stay open. The checker prints JSON and returns 0 for verified, 1 for incomplete or 2 for invalid input.

Obtain the candidate ID and verification records independently of the worker. The checker compares records and leaves files untouched. It cannot authenticate the records, run the tests or approve a release. See the [version 1 contract](skills/autshift/references/handoff.md).

## Check local resources

The resource script reads local metrics and prints JSON. CPU load and available memory require `psutil`. Without it, you still get disk space and logical CPU counts. Pass `--nvidia` to query a local installation of `nvidia-smi`. A `null` value means the reading was unavailable.

Run the resource check and tests from the repository root.

```sh
uv run python -I -B skills/autshift/scripts/resources.py
uv run python -B -m unittest discover -s tests -v
```

## Further reading

The skill instructions and reference files are in English.

[Coordinator instructions](skills/autshift/SKILL.md) · [Example requests](skills/autshift/references/requests.md) · [Resource checks](skills/autshift/references/resources.md) · [Resuming work](skills/autshift/references/continuity.md)

The [research archive](docs/research/next/README.md) covers the original implementation, Codex integration, [build vs reuse](docs/research/next/matrix.md), costs and [reproducible experiments](docs/research/next/experiments). Its measurements refer to the documented baseline. Production performance has yet to be measured.

## License

AutShift Next is licensed under the [Apache License 2.0](LICENSE). The [skill directory](skills/autshift/LICENSE) includes a copy for standalone installations. See [third-party notices](THIRD_PARTY_NOTICES.md) for external components.
