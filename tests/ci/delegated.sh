#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Only a transient systemd unit is created. All project code runs as the runner.
set -euo pipefail
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$(id -u)" != 0
case "$1" in
  tests/live_local_codex.py|tests/probe_limits.py|tests/test_live_cpu.py|skills/autshift/scripts/dispatcher.py) ;;
  *) exit 2 ;;
esac
sudo -n systemd-run --quiet --collect --wait --pipe --same-dir \
  --property="User=$(id -un)" --property=Delegate=yes --property=DelegateSubgroup=manager \
  --property=TasksMax=256 --property=MemoryMax=2304M --property=RuntimeMaxSec=420 \
  --setenv=GITHUB_ACTIONS=true --setenv="PATH=$PATH" \
  /bin/bash -euc '
    test "$(id -u)" != 0
    subgroup=/sys/fs/cgroup$(cut -d : -f3 /proc/self/cgroup)
    test "$(basename "$subgroup")" = manager
    root=$(dirname "$subgroup")
    echo "+cpu +memory" > "$root/cgroup.subtree_control"
    exec /usr/bin/python3 -I -B "$@" --cgroup-root "$root"
  ' autshift "$@"
