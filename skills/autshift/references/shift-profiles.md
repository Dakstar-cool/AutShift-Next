# Monitor the machine and protect a Codex reserve

Select a profile explicitly on `start` or `serve`. Each enables [adaptive dispatch](adaptive.md), usage reporting and a background CPU and memory sampler. Existing commands without a profile keep their previous behavior. Adaptive dispatch requires Python 3.12+ with `psutil`. Keep the usual [process limits](limits.md) for your platform.

| Profile | Suggested use | CPU ceiling | Keep free on host | Concurrent operations | Leave in Codex |
|---|---|---:|---:|---:|---:|
| `night` | Unattended queue | 85% | 2048 MiB | 4 | 20% |
| `autonomous` | Daytime background work | 60% | 3072 MiB | 3 | 30% |
| `hybrid` | Interactive use on this machine | 30% | 4096 MiB | 2 | 50% |

These are initial defaults. Lower `--jobs` or `--cpu-percent` and raise `--reserve-mib` or `--codex-reserve-percent` as needed. Conflicting settings fail validation. The separate `--memory-mib` cap for managed workers defaults to 2048 MiB total. Tests and model turns share slots. Profiles use orchestration even under `--execution auto` and reject forced direct execution.

## Check capacity

From the project directory on Windows, set the three paths to your Python interpreter, installed skill and Codex executable. Use a trusted project with an existing ChatGPT login.

~~~powershell
& $python -I -B $worker capacity --cwd $repo --codex $codex --profile hybrid
~~~

This reads the shared account quota through a short-lived App Server without creating a ledger, thread or turn. Check `account.known`, `account.gate` and `available` even on exit code zero. On Linux supply a delegated `--cgroup-root` or accept weaker limits explicitly with `--portable`. Native macOS requires `--portable`. In Lima the guest reports its own load and account.

A nonempty `host_hold` explains why even a minimum-size operation cannot start. In a running queue, `status.capacity.probe_wait` identifies the resource holding up a standalone account probe.

## Monitor a prepared queue

~~~powershell
& $python -I -B $worker --db $db start --cwd $repo --codex $codex --profile hybrid --jobs 1 --drain
& $python -I -B $worker --db $db status
~~~

Read `active` and `capacity.age_seconds`. A stopped run leaves a summary. The monitor samples host CPU and available RAM about every two seconds even with all slots occupied. After six seconds without a reading, current values become unknown. Peak CPU, minimum available memory and missed samples cover the current run. The ledger keeps one report. A fresh monitor sample can tighten the usual pre-dispatch checks. Running jobs retain their assigned caps.

The dispatcher reads the shared Codex bucket before the first batch and after each turn. The lowest remaining percentage across reported windows controls new turns, including retries and continuations. Check model-specific limits separately. The service permission in `allowed` can be true even when the profile blocks work.

- A null `gate` permits new turns within host limits. Within ten percentage points above the reserve, `codex_serial` allows one model turn at a time.
- At or below the reserve, `codex_reserve` defers model work. Denied, unknown, missing or expired readings also defer it. Local tests on saved edits remain eligible.
- A reading expires after 60 seconds or at a window reset. Unknown readings can be retried after 30 seconds. A separate refresh requires queued model work, host capacity and no running operations. Wait for a fresh reading before resuming. The idle timeout still applies. Restart the dispatcher with the same profile if it exits with deferred jobs.
- After at least a minute of comparable readings, `percentage_points_per_hour` estimates the change in the lowest remaining percentage. A window change clears the estimate. The reserve is an admission threshold. Other clients and in-flight turns can consume more than the remaining margin.

Set `--codex-reserve-percent 100` to exercise the gate with a prepared queue while keeping all new model turns on hold.
