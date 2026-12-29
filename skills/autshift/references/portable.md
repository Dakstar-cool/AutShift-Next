# Build and test profiles

The [dispatcher](../scripts/dispatcher.py) runs fixed checks in a trusted directory. Use Python 3.12+ with SQLite, Git for managed edits, and just the tools your checks require. Keep dependencies, the Python environment and the dispatcher outside writable worktrees. Prepare dependencies in advance. Verify tool binaries, toolchain configuration, project code and wrappers. A build or test runs **as your account**. It can access files, credentials and the network. A worktree separates Git changes. It provides no isolation for running code.

## Check a checkout

Run `check` from the AutShift Next root to try the same two tests under one of the [execution modes](limits.md). It needs no ledger, ChatGPT login, model call or Git metadata. On Windows the dispatcher selects a Job Object automatically.

~~~powershell
uv run --offline --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --cwd . --test tests/test_verify.py --check unittest:tests/test_planning.py
~~~

For Linux hard limits, set `domain` to an existing, delegated cgroup v2 domain with CPU and memory controllers enabled for children. Replace the example path with the absolute path assigned to your account.

~~~sh
domain=/sys/fs/cgroup/autshift
uv run --offline --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --cgroup-root "$domain" --cwd . --test tests/test_verify.py --check unittest:tests/test_planning.py
~~~

For native macOS or Linux, use the following command only when you accept execution **without hard CPU or memory limits**.

~~~sh
uv run --offline --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --portable --cwd . --test tests/test_verify.py --check unittest:tests/test_planning.py
~~~

Pick a project root where the selected manifests and relative paths exist. Use forward slashes and exact filenames made of ASCII letters, digits, underscores, hyphens and filename dots. No shell, glob, arbitrary option, command string or automatic discovery of project types. Each repeated `--check` adds one check. The legacy `--test` spelling is equivalent.

| Example specification | Build and test behavior | Success evidence |
|---|---|---|
| `tests/test_queue.py` or `unittest:tests/test_queue.py` | Isolated Python unittest, explicit `tests/.../test_*.py` | A successful case in the worker's binary result |
| `pytest:pkg/test_api.py` | [pytest](https://docs.pytest.org/en/stable/how-to/output.html) installed in the dispatcher's Python environment. Isolated interpreter, cache provider off | Fresh JUnit XML with an executed case |
| `node:tests/order.test.mjs` | [Node.js](https://nodejs.org/api/test.html) 20+ and `node:test` in a single .js, .cjs or .mjs file | Passing leaf events, excluding file wrappers, skips and TODOs |
| `gradle:test` or `gradle:apps:mobile:testDebugUnitTest#org.example.OrderTest` | JVM or Android local unit tests. Java runs the project's [Gradle wrapper](https://docs.gradle.org/current/userguide/command_line_interface.html) JAR directly with `--offline --no-daemon --no-parallel --max-workers=1 --no-build-cache`, strict dependency verification, Kotlin in process and `--rerun` on the test task | New or changed `<module>/build/test-results/<task>/TEST-*.xml`. Module names must match directories. Use an optional exact class filter |
| `ctest` | C or C++. Configure root CMakeLists.txt in a temporary directory, build Debug with one job, run [CTest](https://cmake.org/cmake/help/latest/manual/ctest.1.html) 3.21+ with JUnit output | Fresh XML with an executed case |
| `go` | [Go](https://pkg.go.dev/cmd/go) module, `go test -mod=readonly -json -count=1 ./...` | Completed test and package events with a pass |
| `cargo` | Rust project with Cargo.lock, [cargo test --frozen](https://doc.rust-lang.org/cargo/commands/cargo-test.html) using the standard libtest harness | Matching test counts and successful summaries |

Install a matching JDK, SDK, Gradle distribution and dependencies beforehand. Wrapper bootstrap may fetch a missing distribution even in offline mode. For offline Go use a populated cache with `GOPROXY=off` and `GOTOOLCHAIN=local`. Project-specific plugins, scripts and tests can initiate their own downloads. Put generated files outside the checkout or configure project ignores. The coordinator checks the clean Git state again after tests. Use an isolated copy for a project that writes tracked files.

## Execute managed jobs

For [reviews](dispatcher.md) and [parallel edits](parallel.md), keep the ledger, checkout and all worktrees on one local filesystem on the same host. Worker turns require the normal ChatGPT sign-in in Codex on that host. Use an absolute path to the installed `codex.exe` on Windows or an executable `codex` or `codex.js` on Linux and macOS, outside the project.

After queuing approved edits on Linux, set `db` and `repo` to your ledger and checkout. Use the delegated `domain` from the Linux example above. Start two slots and inspect queue status.

~~~sh
worker="$PWD/skills/autshift/scripts/dispatcher.py"
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" start --cgroup-root "$domain" --cwd "$repo" --codex "$(command -v codex)" --jobs 2 --allow-edits
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" status
~~~

Wait for the dispatcher to stop and review the passed attempts. Substitute your own approved IDs and check before running integration.

~~~sh
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" integrate --cgroup-root "$domain" --branch qa --attempt p1 --attempt m1 --check node:tests/contract.test.js
~~~

Use `--check` at `submit-edit` to pin the required checks and at `integrate` to add further checks. Run 1–16 distinct checks per batch, including the deduplicated union for integration. The dispatcher checks explicit files before launch and again before use. One deadline covers the batch, including compilation. The first failed command, empty or fully skipped profile, missing tool, unreadable report or timeout stops promotion. A passed profile cannot mask a later failure. Go and Cargo reject output reaching the 256 KiB capture limit. Each XML report set is limited to 16 MiB. Reports inside the project remain subject to its retention policy.

`check` prints aggregate `count` (including skips), `skipped`, `passed`, `reason`, `limit_mode` and `hard_limits`. A failed command may stop before its cases can be counted. Exit status 0 means passed, 1 means checks failed, 2 means invalid input and 4 indicates a runtime error such as a failed quota preflight. The dispatcher does not copy compiler logs or test stdout into the ledger. Diagnose failures in a trusted disposable copy.

For [independent unittest files](execution.md#run-independent-unittest-files), `--test-jobs 2` can run two files concurrently within one batch. Keep the default of 1 for other profiles and for files that share mutable state. In adaptive mode `--check-jobs` sets the separate limit on concurrent batches.

## Process guarantees

Select the execution mode on each `start`, `serve`, `check`, `integrate` and `retry-checks` invocation. Windows rejects both POSIX options. Linux requires exactly one. Native macOS requires `--portable`.

| Host and option | Scope and cleanup | CPU and memory |
|---|---|---|
| Windows 10+ | A verified [Job Object](../scripts/winjob.py) per launched process tree with kill on close | Hard CPU and aggregate committed memory limits within the job |
| Linux `--cgroup-root PATH` | A new [cgroup v2](../scripts/linux_quota.py) leaf for each supervised launch. Cleanup uses `cgroup.kill`, including descendants that change sessions but stay in the leaf | CPU time as a percentage of the CPUs available through the dispatcher's affinity mask. Aggregate `memory.max` with swap disabled |
| Linux or macOS `--portable` | The [supervisor](../scripts/process_host.py) cleans up the original process group. Descendants that leave the group may survive | No hard CPU or memory quota. Linux attempts to narrow CPU affinity. Numeric budgets still guide admission and slot allocation |
| macOS through [mac_guest.py](../scripts/mac_guest.py) | A trusted, already running Lima Linux VM executes the action with `--systemd-user` or `--cgroup-root` | Linux limits inside the guest only. Native macOS processes and the hypervisor remain outside those limits |

With `--cgroup-root`, a short-lived Python process tests actual migration into a controlled leaf. The launcher checks membership and the configured limits again before each real command can execute. A failed check blocks execution under that configuration. AutShift never switches automatically to `--portable`. Inspect the job's `limits` and the command's `limit_mode` and `hard_limits`. The controls exclude the dispatcher, unrelated processes, external services, remote inference, GPU and disk use.

See [resource limits and validation](limits.md) for delegation, guest commands, the optional load probe and CI guidance.
