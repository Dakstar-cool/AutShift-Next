# Background Codex workers

This guide covers the default [dispatcher](../scripts/dispatcher.py) mode for approved read-only tasks such as code reviews and test design. It runs one turn at a time for a single [ledger](ledger.md). It starts neither a system service nor a login task. It does not control existing desktop chats. For multiple slots, code changes and joint testing, see [parallel edits and integration](parallel.md).

[Adaptive dispatch](adaptive.md) adds live capacity checks, priority overrides, pause and resume. It requires `psutil` and upgrades even a single-slot ledger to schema 3. Default FIFO dispatch works without `psutil`. The [duration forecast](recovery.md#read-a-duration-forecast) uses timing history from adaptive runs.

See [execution and context](execution.md) for `--execution auto` on a single independent task, `--reuse-process` for consecutive fresh reviews and optional source excerpts on submission. Process reuse opens a new chat for each task. To continue a specific chat, use `--resume-from` instead.

## Before the first job

- Use Python 3.12+ with SQLite and a trusted Codex CLI with App Server support. The PowerShell example uses Windows 10+ and native `codex.exe`. On Linux and macOS, provide the absolute path to the installed executable `codex` or `codex.js` outside the checkout.
- Every managed Codex turn requires the normal ChatGPT sign-in on the machine running App Server, including a Linux guest. The dispatcher checks the account and requires the OpenAI provider. It rejects API-key authentication and other providers. Turns use the account's normal allowance. Standalone [build and test checks](portable.md) run locally without a chat.
- Choose [resource limits](limits.md) before starting the queue. Windows uses Job Objects. Linux accepts `--cgroup-root PATH` for hard quotas. On Linux and native macOS, `--portable` explicitly allows execution without hard CPU and memory limits.
- Use one private local directory for the ledger, lock file and prompts. Keep it outside an isolated, trusted checkout. Protect both directories, the Codex profile and the skill installation from other writers. Do not copy a running database, rename its lock file or use a network, synchronized or shared path. Use the same checkout path for the life of the queue.
- Review the instructions and configuration in the profile and checkout. Codex may send context to its provider and keep thread history. Read-only mode still allows reading local data and running permitted commands. Keep sensitive files out of reach. Never queue secrets. An answer is untrusted text.
- In this default mode the first `submit`, `start` or `serve` opts this ledger into SQLite schema 2. Make a backup of an idle ledger before upgrading. Existing plans, attempts and events stay intact. Old clients reject the new schema. The plan and evidence formats stay at v1.

## First review in PowerShell

Start in a trusted clone of AutShift Next with uv installed. Set `$codex` to your installed native executable outside the checkout. The sample uses the Windows command lookup when the native binary is on PATH. With an npm install, supply the absolute path to the vendor binary. A `.cmd` shim will be rejected.

~~~powershell
$codex = (Get-Command codex.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$checkout = (Get-Location).Path
$scripts = Join-Path $checkout 'skills/autshift/scripts'
$shift = Join-Path $scripts 'shift.py'
$worker = Join-Path $scripts 'dispatcher.py'
$session = Join-Path (Split-Path -Parent $checkout) ('shift-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $session -ErrorAction Stop | Out-Null
$db = Join-Path $session 'review.db'
$plan = Join-Path $session 'plan.json'
$brief = Join-Path $session 'brief.txt'
'{"v":1,"plan":1,"goal":"audit","tasks":[{"id":"audit","required":["review"],"depends_on":[],"priority":1,"resources":{}},{"id":"followup","required":["test-design"],"depends_on":[],"priority":2,"resources":{}}]}' | Set-Content -LiteralPath $plan -Encoding UTF8
'Read skills/autshift/scripts/ledger.py. Explain when a completed attempt is verified. Cite the functions and propose one regression test. Make no changes.' | Set-Content -LiteralPath $brief -Encoding UTF8
uv run --offline --python 3.12 python -I -B $shift --db $db init --plan $plan
uv run --offline --python 3.12 python -I -B $worker --db $db submit --cwd $checkout --plan 1 --task audit --attempt a1 --prompt-file $brief
~~~

Both commands run locally. Inspect the ledger and brief before continuing. Starting the worker sends the queued task to Codex. A running dispatcher also picks up new submissions.

~~~powershell
uv run --offline --python 3.12 python -I -B $worker --db $db start --cwd $checkout --codex $codex --cpu-percent 25 --memory-mib 2048 --timeout 300 --idle 60
uv run --offline --python 3.12 python -I -B $worker --db $db status
uv run --offline --python 3.12 python -I -B $worker --db $db result --attempt a1
~~~

Use `serve` in place of `start` for a foreground run. Background mode starts Python directly with fixed arguments and disconnected standard streams. Windows uses `CREATE_NO_WINDOW` and rejects paths containing percent signs. POSIX uses a new session. A response of `state=started` confirms startup only. Read `status` and `result` for completion. If the idle timer has expired, start the queue again.

For a [finite batch](recovery.md#finish-a-finite-batch), add `--drain` to either command. The dispatcher exits immediately on an empty queue. Paused and deferred jobs still count as work and remain subject to `--idle`. A fast `start --drain` can return `state=stopped` with `exit_reason` set to `empty`, `idle`, `shutdown` or, for forced direct execution with new arrivals, `pending`. You can submit new jobs after exit.

## Linux and macOS

Use the same queue commands with paths local to the execution host. In this Linux example, `db`, `checkout`, `codex` and `domain` are absolute paths to the initialized ledger, trusted checkout, Codex executable and delegated cgroup v2 domain. The domain must have no direct member processes and must already delegate CPU and memory to its children.

~~~sh
worker="$PWD/skills/autshift/scripts/dispatcher.py"
python3 -I -B "$worker" --db "$db" start --cwd "$checkout" --codex "$codex" --cgroup-root "$domain" --cpu-percent 25 --memory-mib 2048
python3 -I -B "$worker" --db "$db" status
~~~

For `start` and `serve`, Linux requires either `--cgroup-root PATH` or `--portable`. Native macOS requires `--portable`. The selection applies to the lifetime of that dispatcher. Submit and inspect tasks without either option. To run with hard quotas from macOS, use [mac_guest.py](../scripts/mac_guest.py) with an existing trusted Lima Linux VM. Keep the queue, checkout, tools, ChatGPT sign-in and delegated domain in that guest. Follow the [guest setup and verification guide](limits.md). If a connection drops, inspect the guest queue before retrying.

## Operating the queue

Run `dispatcher.py --db PATH COMMAND` through the same interpreter. Each submission claims a task atomically and supplies the expected `--plan` version. Use unique attempt IDs. If a task has prerequisites, supply `--candidate BUILD` for an independently confirmed build. The dispatcher checks the prerequisite evidence at submission and before dispatch. It does not pin the checkout. Keep it stable and recheck it before accepting a result.

| Command | Behavior |
|---|---|
| `submit --cwd DIR --plan 1 --task audit --attempt a1 --prompt-file FILE` | Queue an explicit UTF-8 brief of up to 64 KiB. Only queued tasks run, in submission order. A planner recommendation alone starts nothing. |
| `submit … --model MODEL` | Request a visible model from `model/list`. The default comes from the current account's catalog. An unavailable explicit choice stops the attempt. The coordinator's profile is unchanged. |
| `submit … --task followup --attempt a2 --resume-from a1` | Continue the latest completed, still-owned chat in this plan. Uses its model unless overridden. The server must confirm the same idle thread, directory and last completed turn. Use a new brief. |
| `steer --attempt a1 --prompt-file FILE` | Request additional instructions for the current turn. Wait for `steer_ack` in `delivery`. A request can lose a race with completion and remain unconfirmed. |
| `interrupt --attempt a1` | Cancel a queued task or request interruption of the active turn. Check the actual outcome. An acknowledgement alone does not establish interruption. |
| `shutdown` | Finish the current job and leave other jobs queued. To stop the current turn too, request `interrupt` separately. |
| `status` | Show the current plan's jobs, dispatcher lock, last registered PID, drain flag, errors and recovery requirement. The PID is informational. |
| `result --attempt a1` | Read the stored answer, model, applied limits, delivery and thread/turn IDs. The queue retains answers and identifiers locally. |
| `recover --attempt a1 --stopped` | After confirming shutdown and reconciling external effects, release an unresolved job under the exclusive lock. This does not signal a process. |

The default turn timeout is 300 seconds. At timeout the client requests interruption and allows up to five more seconds for confirmation. Startup, RPC handshakes and cleanup take additional time. The dispatcher exits after 60 idle seconds by default. Exit codes are 0 for a successful command, 1 for unsuccessful checks or integration, 2 for invalid input, 3 for conflicts and 4 for storage or runtime errors. Always inspect the recorded turn state.

## Recovery and acceptance

1. Check `status` and the attempt's `result`. For active work, wait or use `interrupt`. Do not use manual ledger commands to race a managed turn. For a blocked head of the queue, inspect `error`, adjust the caps or cancel that item. Read-only reviews never retry automatically. Only `submit-edit` supports [authorized repairs](recovery.md) after a confirmed test failure.
2. If the service has exited with `starting`, `running` or `uncertain`, check the chat, outstanding processes, artifacts and any side effects. An RPC may have succeeded before its response was lost. Only after confirming the old work has stopped, use `recover --attempt ID --stopped`. Restarting cannot replay that job.
3. A confirmed `failed` turn drains the queue. An `interrupted` turn allows independent jobs to continue. Reconcile either outcome with `shift.py stop --attempt ID --stopped` once it is safe. Submit a new attempt ID to retry. Check dependencies again before restarting.
4. A `completed` turn becomes `review`. Verify the candidate with independent evidence through [the handoff contract](handoff.md) and `shift.py accept`. Never execute commands in a response automatically.

## Boundaries

The worker talks to [Codex App Server](https://learn.chatgpt.com/docs/app-server) over private stdio. It requests read-only access, no sandbox network access and no approvals. It disables apps, plugins, hooks, nested agents and web search for its process. It checks effective MCP configuration, restarting once with named servers disabled if needed. No model turn starts while the checked configuration still has enabled MCP servers. The server itself needs connectivity to Codex. Use a trusted CLI and configuration. This adapter does not provide whole-machine isolation.

The [Windows Job Object](../scripts/winjob.py) covers each new App Server process and descendants in that job. The child is created suspended with the job attached. The launcher verifies membership and both limits before resuming the thread. Closing the private job terminates its remaining processes. External services, remote inference, the dispatcher itself, unrelated processes, GPU and disk use are outside the cap.

On Windows, `--cpu-percent` is a hard cap of 1–100 percent of available processor capacity, relative to any enclosing job. `--memory-mib` limits aggregate committed memory.

On Linux with `--cgroup-root`, a short-lived Python process tests actual placement before queue reservation. Each new worker starts behind a gate. The [process host](../scripts/process_host.py) moves it to a new leaf, verifies membership and reads back the CPU, memory, swap and group OOM controls before allowing execution. A failure stops that launch without switching to portable mode. CPU percentages use the CPUs allowed by the dispatcher's affinity mask. For example, 25% of four available CPUs allows one CPU's worth of aggregate time. The leaf limits aggregate memory, disables swap and uses `cgroup.kill` for cleanup. Descendants that create another session remain covered while they stay in the leaf.

With `--portable`, the supervisor cleans up the original process group. A descendant that changes groups can survive. Linux attempts to restrict CPU affinity. Neither platform enforces hard CPU time or memory limits in this mode. Check the command's `limit_mode` and `hard_limits` and the attempt's `limits` before relying on a particular policy.

Before submitting, use the [resource guide](resources.md) to check actual headroom. FIFO compares declared CPU and memory needs to the configured budgets. For disk or GPU requirements use [adaptive scheduling](adaptive.md) or dispatch manually. Neither mode guarantees available capacity.

See Microsoft's [process creation attributes](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-updateprocthreadattribute), [CPU rate control](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_cpu_rate_control_information) and [job memory limits](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-jobobject_extended_limit_information).
