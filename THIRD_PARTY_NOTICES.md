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
| [Codex](https://github.com/openai/codex) | Host for the skill and optional [App Server](https://learn.chatgpt.com/docs/app-server) stdio integration tested with CLI 0.147.0 | Supplied separately. Access to hosted services is subject to their own terms |
| [Windows Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects) | Optional [background dispatch and process limits](skills/autshift/references/dispatcher.md) | OS components, installed separately. No Windows binaries or SDK headers are bundled |

The [build and test profiles](skills/autshift/references/portable.md) invoke optional, separately installed tools. These include pytest, Node.js, the JDK, the project's Gradle Wrapper, CMake, CTest, native compilers, Go and Cargo. Their own distribution and licensing terms apply. No toolchains or wrappers are bundled.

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
