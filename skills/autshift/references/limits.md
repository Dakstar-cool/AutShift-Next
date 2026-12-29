# CPU and memory limits

Run these examples from an AutShift Next checkout. Use trusted code, tools and configuration. See the [dispatcher](dispatcher.md), [test profiles](portable.md) and [parallel edits](parallel.md).

| Worker host | Select | Enforcement |
|---|---|---|
| Windows | Default | Job Object, hard CPU rate and committed memory |
| Linux | `--cgroup-root PATH` | Kernel CPU bandwidth, charged memory and no swap for each worker tree |
| Mac controlling Lima | [mac_guest.py](../scripts/mac_guest.py) | Same Linux controls inside the VM |
| Native macOS or Linux | `--portable` | No hard limits. POSIX process group and best-effort Linux affinity |

On POSIX you must select a mode for every launch, including tests during integration and retries. The dispatcher refuses missing, conflicting or unavailable modes. Check `hard_limits` and `limit_mode` in its JSON. Use `passed` or the corresponding task state to decide whether the work succeeded.

## Linux

Use cgroup v2 with CPU and memory delegated to the account running the dispatcher. It must be possible to create and remove a private leaf, migrate a child from its original group, write the four controls below and use `cgroup.kill`. The parent must have no direct processes and enable both controllers in `cgroup.subtree_control`. Linux also checks migration permission at the common ancestor. A writable directory by itself is insufficient. Leave the system root and unrelated groups alone. [Kernel reference](https://docs.kernel.org/admin-guide/cgroup-v2.html) · [systemd delegation](https://systemd.io/CGROUP_DELEGATION/)

A temporary user service works with a user D-Bus session and both controllers delegated to the user manager. The recipe assumes systemd 254+, a unified hierarchy under `/sys/fs/cgroup` and Python 3.12+ at `/usr/bin/python3`. It puts the manager in a sibling of the worker leaves. Use a shell in the trusted checkout.

~~~sh
with_limits() {
  systemd-run --user --quiet --collect --wait --pipe --same-dir \
    --property=Delegate=yes --property=DelegateSubgroup=manager \
    /bin/bash -euc '
      here=/sys/fs/cgroup$(cut -d : -f3 /proc/self/cgroup)
      test "$(basename "$here")" = manager
      root=$(dirname "$here")
      echo "+cpu +memory" > "$root/cgroup.subtree_control"
      exec /usr/bin/python3 -I -B "$@" --cgroup-root "$root"
    ' autshift "$@"
}
with_limits tests/probe_limits.py
with_limits skills/autshift/scripts/dispatcher.py check --cwd . \
  --cpu-percent 25 --memory-mib 256 --test tests/test_verify.py
~~~

If the user bus or user delegation is unavailable, an administrator can use a transient system service. Replace `systemd-run --user` in the function with `sudo systemd-run --property="User=$(id -un)"` from the worker account. Keep the rest of the command, particularly both delegation properties. Run project code as an unprivileged user. In a transient unit use `serve` in the foreground. For `start` use a persistent delegation that will survive the parent exiting. Use stable paths to the checkout, database and installed Codex. For an existing delegation, pass its absolute path directly.

~~~sh
python3 -I -B skills/autshift/scripts/dispatcher.py check --cwd . \
  --cgroup-root /sys/fs/cgroup/autshift --test tests/test_verify.py
~~~

### What is capped

- `--jobs N` splits both budgets by integer division. With two slots, 41% and 1025 MiB become 20% and 512 MiB per slot. Each invocation has its own budget. Independent dispatchers do not share a global quota.
- `cpu.max` uses a 100,000 µs period. A 25% budget on two CPUs in the inherited affinity mask permits 50,000 µs of CPU time per period across all members. A short sample can span partial periods. Other host constraints can reduce throughput.
- `memory.max` caps memory charged to the cgroup, including charged cache. `memory.swap.max=0` disables swap for the leaf. `memory.oom.group=1` requests group termination on a cgroup OOM. Reclaim and brief overages are possible. A worker killed by the OOM controller fails the check.
- Before accepting a launch the dispatcher tries a real migration. For every worker, a small isolated bootstrap joins the verified leaf itself. The parent checks membership and reads back the controls before releasing the bootstrap to execute the target. Failure closes the gate. The host and the session supervisor have independent cleanup handles. On shutdown `cgroup.kill` also reaches descendants that changed session. An abrupt host crash may leave an empty directory for the service owner.
- Scope includes Codex App Server, its child processes and the separately launched build and test trees. The coordinator, supervisor, Git operations outside workers, pre-existing daemons, external model services and the VM monitor are outside the per-worker budget. Use a dedicated account or VM for isolation. A worker with permission to reconfigure or leave its own cgroup is trusted to respect the delegation.

## macOS

Use an already running trusted [Lima](https://lima-vm.io/) Linux instance. A native Darwin CPU time limit counts process seconds. Per-task policies and address-space limits do not establish both aggregate guarantees for descendants. Native `--portable` explicitly opts out. [XNU resource limits](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/resource.h) · [XNU task policy](https://github.com/apple-oss-distributions/xnu/blob/main/osfmk/kern/task_policy.c)

Keep the code, tools, dependencies, worktrees, database and Codex profile inside the same guest. Use guest paths after `--`. The wrapper checks the platform, Python version, permitted arguments and returned mode. It never provisions the VM or copies credentials. A transport failure can leave guest work running. Inspect the guest ledger before retrying.

~~~sh
python3 -I -B skills/autshift/scripts/mac_guest.py \
  --limactl "$(command -v limactl)" --instance autshift --systemd-user \
  --guest-probe /opt/autshift/tests/probe_limits.py --
python3 -I -B skills/autshift/scripts/mac_guest.py \
  --limactl "$(command -v limactl)" --instance autshift --systemd-user \
  --guest-dispatcher /opt/autshift/skills/autshift/scripts/dispatcher.py -- \
  check --cwd /opt/autshift --cpu-percent 25 --memory-mib 256 --test tests/test_verify.py
~~~

`--systemd-user` needs the guest user manager and delegation described above. It supports the probe, `check`, `serve`, `integrate` and `retry-checks`. For an existing delegation omit that flag and add `--cgroup-root /absolute/guest/domain` after the action, or after `--` for the probe. For `start` use this persistent mode. Only Linux-compatible workloads can use the guest. Keep native Xcode checks in an explicitly portable run.

## Evidence

The load probe should report `passed: true` together with `hard_limits: true`. It measures three CPU contenders, a single 42 MiB allocation and two simultaneous 42 MiB allocations under an 80 MiB cap. It verifies throttling, kernel OOM events, the death of a separate-session child and removal of each leaf. Run it in a disposable delegation with sufficient headroom. It intentionally triggers a local OOM.

Each CPU worker reports readiness and its measured CPU time through a pipe. The probe checks the sender IDs against the group, samples the group while every worker is still alive and releases the workers together. `accounting_gap_usec` compares the group with the sum of the three workers. The allowed difference is the greater of 25 ms and 10% of group usage. `teardown_cpu_usec` records the cost of exiting after the measurement. Quotas remain active during teardown.

On a trusted host with an existing ChatGPT login the optional review sends the pinned public scheduler source and synthetic inputs to Codex. It checks thread history, two exact decision lists and an unchanged workspace. Normal account usage applies. From the Linux checkout, with the function above, run

~~~sh
with_limits tests/live_posix.py --live --codex "$(command -v codex)" --memory-mib 1536
~~~

The manual GitHub workflow `POSIX limits and live Codex` runs separate tests. Its native chats use an empty profile, the actual Codex App Server and Qwen3 4B Instruct via a loopback Ollama instance. The check compares a proposed budget calculation against the dispatcher using Python syntax trees. It never executes generated text. These jobs do not test ChatGPT sign-in. A Mac guest probe measures a Linux VM and labels the host and guest separately. Emulation is excluded from native architecture results.

To run both checks on one Mac, enable `guest` and `chats`, choose `guest_host` and set `chat_scope` to `guest-host`. The native chat runs first. The guest then runs scheduler tests in a transient user service before setting up the separate delegated domain for the load test. Inspect both steps. A successful native turn gives no information about guest quotas.
