# Third-party notices

AutShift builds on the [original project at 2a6f208](https://github.com/Dakstar-cool/AutShift/tree/2a6f2089548c941c79152b522d463da29770f6f6). The skill includes no third-party library source or binaries. The [research notes](docs/research/next/README.md) link to other projects for comparison. Their licenses apply to their respective code.

## External components

| Component | Use | Distribution |
|---|---|---|
| [Python](https://docs.python.org/3/license.html) | Runs the optional handoff and resource checks, research experiments and tests | Installed separately |
| [psutil](https://pypi.org/project/psutil/7.1.0/) | Optional CPU and memory measurements. The reviewed installation was 7.1.0, BSD-3-Clause. Copyright (c) 2009, Jay Loden, Dave Daeschler, Giampaolo Rodola | Installed separately. The skill does not pin or bundle it |
| [NVIDIA System Management Interface](https://docs.nvidia.com/deploy/nvidia-smi/) | Optional local query when the user requests NVIDIA measurements | Provided by the user's environment under NVIDIA's terms |
| [Codex](https://github.com/openai/codex) | Host for the skill | Supplied separately. Access to hosted services is subject to their own terms |

## Maintaining this inventory

Before distributing any third-party material, record its upstream URL, exact version or commit, source path, copyright holder, license expression, relevant exceptions, local modifications, and the destinations of its license and notice files. Review each shipped archive, including standalone skill copies. This inventory does not replace required licenses or attribution notices.
