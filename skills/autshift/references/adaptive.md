# Adaptive dispatch

Use `--adaptive` on `start` or `serve` when reviews, edits and checks need different amounts of CPU or memory. Default FIFO dispatch takes queued work in order, divides the budget equally among configured slots and holds each edit slot through testing. Adaptive dispatch can release the slot after saving the edit, run another task and test the saved commit later.

## Start a queue

Follow the [dispatcher setup](dispatcher.md) and [worktree safeguards](parallel.md). Back up the idle ledger first. Adaptive dispatch uses schema 3 even for a single review slot. The dispatcher needs `psutil` in its Python environment for adaptive scheduling and adaptive check retries. FIFO works without it. Managed turns require the normal ChatGPT sign-in in Codex on the execution host. Approved local checks run with your account permissions.

This Windows PowerShell example uses the variables from the parallel guide. Set `$python` to an absolute Python 3.12+ interpreter path with `psutil`. Submit the example once, with IDs, paths and budgets that fit your own plan. Omit `--allow-edits` for reviews only.

~~~powershell
& $python -I -B $worker --db $db submit-edit --cwd $repo --plan 1 --task parser --attempt p1 --prompt-file $parserBrief --allow-file src/parser.py --check tests/test_parser.py --check-cpu 1 --check-memory-mib 1024
& $python -I -B $worker --db $db start --cwd $repo --codex $codex --allow-edits --adaptive --jobs 2 --check-jobs 1 --cpu-percent 50 --memory-mib 4096 --reserve-mib 1024 --usage
& $python -I -B $worker --db $db status
& $python -I -B $worker --db $db forecast
& $python -I -B $worker --db $db result --attempt p1
~~~

Choose [process limits](limits.md) for execution commands. Windows uses Job Objects. On Linux, add `--cgroup-root PATH` for verified hard quotas. CPU percentages use the CPUs allowed by affinity. Linux and native macOS accept `--portable` with no hard CPU or memory caps. Native macOS requires that flag. For hard limits on a Mac, use [mac_guest.py](../scripts/mac_guest.py) inside the Lima workflow with a Linux guest and guest-local sign-in. A failed quota check blocks launch.

## How work is selected

- `--jobs` allows 1–8 concurrent operations, default 1. `--check-jobs` limits concurrent check batches **within** those slots, default 1. `--cpu-percent` and `--memory-mib` cap the total assigned budget. The scheduler divides available headroom among eligible starts by rank after covering their minima. Running allocations stay fixed.
- `--reserve-mib` leaves a margin in measured available host memory, default 1024 MiB, minimum 256. Each operation requires at least 256 MiB and 1% CPU. Optional `submit-edit` minima `--check-cpu` (whole logical CPUs) and `--check-memory-mib` apply to the check batch. Each must meet or exceed its plan requirement. These options require adaptive dispatch.
- The scheduler considers goal dependencies, priority and path depth. It can start smaller work while a larger request waits. After eight skips an eligible request gets FIFO precedence. Missing required readings defer the affected operation. Disk space and VRAM are estimates. VRAM must fit on one reported NVIDIA device. Measurements cannot guarantee future availability or reserve hardware.
- `status` shows decisions and reasons. `result` adds `schedule.operations` with the assigned budgets. With `--usage` in either mode, `schedule.usage` can contain the latest cumulative token counters for a fresh chat's first turn. Missing data or a resumed chat gives no count. Do not treat that as zero or as a measure of remaining account allowance.

Use [`forecast`](recovery.md#read-a-duration-forecast) to compare pending operation estimates with errors measured in this ledger. Adaptive admission records the estimate in `schedule.operations[].forecast`. Development and repair have separate histories, so the first repair may be a cold start with no numeric estimate even after many development turns. Resource decisions use measured capacity independently of the forecast.

For a [finite batch](recovery.md#finish-a-finite-batch), add `--drain` to `start` or `serve`. A saved edit waiting for checks or a paused job keeps the queue nonempty. The idle timeout still applies.

## Pause and recover

Use these commands after `--db $db`. Check `status` before restarting a stopped dispatcher.

| Command or state | Effect or next step |
|---|---|
| `pause --attempt p1` | Hold queued work or the next check after an active adaptive edit. An active process continues. |
| `priority --attempt p1 --level 0` | Override the pending operation's priority, from 0 (highest) to 4. Use adaptive dispatch for this override. |
| `resume --attempt p1` | Explicitly release a pause. This does not start a dispatcher or continue a Codex conversation. |
| `edit.stage=waiting` | The turn ended and the snapshot is saved. The job can still show `running`. When capacity returns, an active adaptive dispatcher with `--allow-edits` can run checks automatically unless paused. After idle exit or shutdown, restart with the same options. No new turn is needed. |
| Interrupted `checking` with a snapshot | Confirm previous processes stopped. Run `retry-checks --attempt p1 --stopped` with the platform option. The checkout and saved commit must still match. Adaptive retries recheck headroom within the recorded check budget. A Linux cgroup run requires a verified cgroup again. |
| Other unresolved launch | Inspect the chat and worktree. Only after confirming the writer stopped, use `recover --attempt p1 --stopped` to cancel the attempt. |

`shutdown` drains active work. A failed check also drains the dispatcher unless it queues an authorized [repair](recovery.md). Follow `repair.latest` in the original attempt's `result`. Restart with `--adaptive --allow-edits` for a pending repair of an adaptive edit. Review the latest result before [integration and acceptance](parallel.md).
