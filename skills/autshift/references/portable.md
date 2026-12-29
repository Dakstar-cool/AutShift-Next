# Portable builds and tests

The [dispatcher](../scripts/dispatcher.py) runs fixed checks in a trusted directory. Use Python 3.12+ with SQLite, Git for managed edits, and just the tools your checks require. Keep dependencies, the Python environment and the dispatcher outside writable worktrees. Prepare dependencies in advance. Verify tool binaries, toolchain configuration, project code and wrappers. A build or test runs **as your account**. It can access files, credentials and the network. A worktree separates Git changes. It provides no isolation for running code.

## Check a checkout

From the AutShift Next root, run one of these examples. No database, model call or Git metadata is needed for `check`. On Linux and macOS, use `--portable` only when the weaker limits below are acceptable.

~~~powershell
uv run --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --cwd . --test tests/test_verify.py --check unittest:tests/test_planning.py
~~~

~~~sh
uv run --python 3.12 python -I -B skills/autshift/scripts/dispatcher.py check --portable --cwd . --test tests/test_verify.py --check unittest:tests/test_planning.py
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

For [reviews](dispatcher.md) and [parallel edits](parallel.md), keep the ledger, checkout and all worktrees on one local filesystem on the same host. Use an absolute installed `codex.exe` on Windows or an executable `codex` or `codex.js` on Linux and macOS, outside the project. After creating and queuing an approved plan, these POSIX examples start two slots and later integrate passed attempts. Replace the sample paths and attempt names with the approved ones. Wait for the queue to finish before integration.

~~~sh
worker="$PWD/skills/autshift/scripts/dispatcher.py"
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" start --portable --cwd "$repo" --codex "$(command -v codex)" --jobs 2 --allow-edits
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" status
uv run --offline --python 3.12 python -I -B "$worker" --db "$db" integrate --portable --branch qa --attempt p1 --attempt m1 --check node:tests/contract.test.js
~~~

Use `--check` at `submit-edit` to pin the required checks and at `integrate` to add further checks. Run 1–16 distinct checks per batch, including the deduplicated union for integration. The dispatcher checks explicit files before launch and again before use. One deadline covers the batch, including compilation. The first failed command, empty or fully skipped profile, missing tool, unreadable report or timeout stops promotion. A passed profile cannot mask a later failure. Go and Cargo reject output reaching the 256 KiB capture limit. Each XML report set is limited to 16 MiB. Reports inside the project remain subject to its retention policy.

`check` prints aggregate `count` (including skips), `skipped`, `passed`, `reason`, `limit_mode` and `hard_limits`. A failed command may stop before its cases can be counted. Exit status 0 means passed, 1 means checks failed and 2 means invalid input. The dispatcher does not copy compiler logs or test stdout into the ledger. Diagnose failures in a trusted disposable copy.

## Process guarantees

| Host | Start and cleanup | CPU and memory |
|---|---|---|
| Windows 10+ | Hidden Python process. Each worker or check runs in a verified [Job Object](../scripts/winjob.py) with kill on close | Hard CPU and aggregate committed memory limits within the job |
| Linux | New session for background mode. A supervisor closes the original process group when the host exits or the scope ends | Best-effort CPU affinity within the inherited set. No hard CPU time or memory quota |
| macOS | Same session and process group model as Linux | Accounting and slot selection only. No CPU affinity or hard memory quota |

POSIX requires `--portable` on `start`, `serve`, `integrate`, `retry-checks` and `check`. Windows rejects that flag. The numeric budgets still affect admission and are divided among slots. If hard quotas are required, use a separately managed environment that enforces them. Inspect `limits` on each job. Detached processes that change group or session can survive POSIX cleanup. External services, remote inference, devices and unrelated processes are outside all these controls.

The [CI workflow](../../../.github/workflows/portable.yml) runs local fixtures and Git integration on three systems without Codex credentials. A live model turn requires a separate authorized account and its own validation.
