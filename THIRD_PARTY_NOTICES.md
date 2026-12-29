# Third-party notices

AutShift builds on the [original project at 2a6f208](https://github.com/Dakstar-cool/AutShift/tree/2a6f2089548c941c79152b522d463da29770f6f6). The skill includes no third-party library source or binaries. The [research notes](docs/research/next/README.md) link to other projects for comparison. Their licenses apply to their respective code.

## External components

| Component | Use | Distribution |
|---|---|---|
| [Python](https://docs.python.org/3/license.html) | Runs the optional coordinator, checks, experiments and tests. The coordinator uses the standard library, including graphlib and sqlite3 | Installed separately |
| [SQLite](https://www.sqlite.org/copyright.html) | Local state storage through Python's sqlite3 module. SQLite core is in the public domain | Supplied by the Python installation or OS |
| [Git](https://github.com/git/git/blob/v2.51.0/COPYING) | Clean checkout identification, [detached worktrees and local integration](skills/autshift/references/parallel.md) through the Git CLI, tested with 2.51.0. Git is GPL-2.0-only with separate terms for some files | Installed separately. No Git sources or executables are distributed |
| [psutil](https://pypi.org/project/psutil/7.1.0/) | Optional CPU and memory measurements. The reviewed installation was 7.1.0, BSD-3-Clause. Copyright (c) 2009, Jay Loden, Dave Daeschler, Giampaolo Rodola | Installed separately. The skill does not pin or bundle it |
| [NVIDIA System Management Interface](https://docs.nvidia.com/deploy/nvidia-smi/) | Optional local query when the user requests NVIDIA measurements | Provided by the user's environment under NVIDIA's terms |
| [Codex](https://github.com/openai/codex) | Host for the skill and optional [App Server](https://learn.chatgpt.com/docs/app-server) stdio integration. The [dispatcher](skills/autshift/references/dispatcher.md) requires ChatGPT sign-in on the execution host | Supplied separately. Access to hosted services is subject to their own terms |
| [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) | [Windows CPU, memory and process lifetime controls](skills/autshift/scripts/winjob.py) | Supplied by Windows. No Windows binaries or SDK headers are bundled |
| [Linux cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html) | Optional [hard CPU and memory limits](skills/autshift/scripts/linux_quota.py) in a delegated domain on Linux, including a Linux guest | Provided by the Linux kernel. The skill uses the host's cgroup filesystem |
| [Lima](https://github.com/lima-vm/lima) | The optional [macOS launcher](skills/autshift/scripts/mac_guest.py) calls an installed `limactl` to run a dispatcher action or load probe inside a trusted, running Linux guest | Lima, its virtualization backend, the guest OS and guest tools are supplied separately |

The [build and test profiles](skills/autshift/references/portable.md) invoke optional, separately installed tools. These include pytest, Node.js, the JDK, the project's Gradle Wrapper, CMake, CTest, native compilers, Go and Cargo. Their own distribution and licensing terms apply. No toolchains or wrappers are bundled.

## Validation and CI dependencies

The [portable checks](.github/workflows/portable.yml) and [manually triggered validation](.github/workflows/limits.yml) use GitHub Actions, [actions/checkout](https://github.com/actions/checkout) and [astral-sh/setup-uv](https://github.com/astral-sh/setup-uv). [uv](https://github.com/astral-sh/uv) also appears in local examples. The [process limits guide](skills/autshift/references/limits.md) describes the execution modes and test scope.

| Validation | External dependencies |
|---|---|
| [Linux delegation](tests/ci/delegated.sh) | The hosted runner uses Bash, `sudo` and systemd's `systemd-run` for a transient delegated unit. The [load probe](tests/probe_limits.py) itself runs as the runner user and uses Python and Linux kernel interfaces |
| [Native App Server with local inference](tests/ci/local_chat.sh) | The optional CI job downloads Codex CLI through npm, [Ollama](https://github.com/ollama/ollama) and the [Qwen3 4B Instruct model](https://ollama.com/library/qwen3:4b-instruct). The [test client](tests/live_local_codex.py) uses a temporary profile and a loopback endpoint. No ChatGPT credentials are required for this fixture |
| [Disposable Lima guest](tests/ci/lima_probe.sh) | The optional guest test uses Lima, [QEMU](https://www.qemu.org/), Homebrew when needed, SSH, `jq` and an [Ubuntu cloud image selected by the CI configuration](tests/ci/limavm.yaml) |

These workflows obtain third-party tools, model weights and VM images separately. None are packaged with AutShift. Consult the corresponding upstream terms before redistributing any of those artifacts.

## Data formats and design references

The adapters and examples are original implementations. No code, generated bindings, binaries, or sample project data from the following projects are included. The linked integration notes identify the reviewed commits and license files.

| Reference | Scope |
|---|---|
| [Beads 0c7c593](docs/integrations/beads.md), MIT | A subset of the JSONL export format. Import requires only a local file |
| [Codex cfbdbdcc, Symphony be10a1b and Crescendo 3050722](docs/integrations/codex-git.md), Apache-2.0 | App Server notification format, distinction between terminal and successful turns, and negative test cases |
| [Snakemake 308320c and GPUQ 0d8187e](docs/integrations/planning.md), MIT | Dependency prioritization and single-device capacity estimates |
| [Ordewell](docs/research/next/orchestrators.md), Apache-2.0, [Agent Hive and AgentForeman](docs/research/next/orchestrators.md), MIT | Versioned plans, explicit ownership, and reconciliation of ambiguous attempts |

## Maintaining this inventory

Before distributing any third-party material, record its upstream URL, exact version or commit, source path, copyright holder, license expression, relevant exceptions, local modifications, and the destinations of its license and notice files. Review each shipped archive, including standalone skill copies. This inventory does not replace required licenses or attribution notices.
