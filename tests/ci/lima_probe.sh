#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run from a fresh GitHub-hosted Mac after checkout and setup-uv.
set -euo pipefail

if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ||
      ${RUNNER_OS:-} != macOS || $(uname -s) != Darwin ]]; then
    echo "This probe is restricted to disposable GitHub-hosted macOS runners." >&2
    exit 2
fi

# Reproduce the same Ubuntu image on both Macs. Lima v2.3.2 selects QEMU
# TCG for a foreign architecture or when the host cannot use HVF.
# https://github.com/lima-vm/lima/blob/v2.3.2/pkg/driver/qemu/qemu.go#L1230-L1255
# Digests from https://github.com/lima-vm/lima/releases/expanded_assets/v2.3.2
arch=x86_64
case "${RUNNER_ARCH:-}:$(uname -m)" in
    ARM64:arm64)
        sha=40fcf4757d218735382c25ac69b82eb6cff87e85f55eb476352372080d92cf51
        ;;
    X64:x86_64)
        sha=ee8fdd7001c04ae27056b212cef451a5453fa9533858a2d74773dc8a179f9f6f
        ;;
    *) echo "Unexpected host architecture." >&2; exit 2 ;;
esac
cd "$(dirname "$0")/../.."
command -v uv >/dev/null
command -v jq >/dev/null
if ! command -v "qemu-system-$arch" >/dev/null || ! command -v qemu-img >/dev/null; then
    export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ANALYTICS=1
    if [[ $RUNNER_ARCH == X64 ]] && ! brew info --json=v2 qemu |
        jq -e '.formulae[0].bottle.stable.files | has("tahoe") or has("sequoia")' >/dev/null; then
        echo "No Intel QEMU bottle available. Use a macos-26 ARM64 runner." >&2
        exit 2
    fi
    brew install --force-bottle qemu >&2
fi
"qemu-system-$arch" -accel help | grep -Fx tcg >&2

# A short, unique path avoids macOS Unix socket length limits. Lima creates its
# temporary SSH keypair here. No host SSH keys, mounts or forwarded agent.
stage=$(mktemp -d /tmp/autshift-lima.XXXXXXXX)
export LIMA_HOME="$stage/instances"
limactl="$stage/bin/limactl"
instance=probe
lima() {
    env -i HOME="$HOME" USER="$USER" PATH="$PATH" LIMA_HOME="$LIMA_HOME" "$limactl" "$@"
}
cleanup() {
    local rc=$?
    trap - EXIT
    if [[ -d "$LIMA_HOME/$instance" ]]; then
        lima delete --force "$instance" >&2 || exit 1
    fi
    if [[ $stage == /tmp/autshift-lima.???????? ]]; then
        rm -rf -- "$stage"
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

version=2.3.2
url="https://github.com/lima-vm/lima/releases/download/v$version/lima-$version-Darwin-$(uname -m).tar.gz"
curl -q --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --max-time 60 --retry 1 --output "$stage/lima.tgz" "$url"
printf '%s  %s\n' "$sha" "$stage/lima.tgz" | shasum -a 256 -c - >&2
tar -xzf "$stage/lima.tgz" -C "$stage"
lima --version >&2
lima start --tty=false --name="$instance" --arch="$arch" --timeout=7m tests/ci/limavm.yaml >&2
guest() {
    lima shell --tty=false --workdir / "$instance" -- "$@"
}
[[ $(guest /usr/bin/uname -m) == "$arch" ]]

# Install only the public probe files, before granting any cgroup permissions.
guest /bin/bash -seu >&2 <<'GUEST'
source /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 && $(uname -r) == 6.* ]]
[[ $(id -u) == 1001 && $(cat /proc/self/cgroup) == 0::/user.slice/user-1001.slice/* ]]
sudo -n install -d -m 700 -o 1001 /opt/autshift
GUEST

# Copy only the trusted runtime and probes through SSH stdin.
COPYFILE_DISABLE=1 tar -cf - tests/probe_limits.py tests/test_planning.py \
    skills/autshift/scripts/*.py | guest /bin/tar -xf - -C /opt/autshift
printf 'Host %s %s, Linux guest %s\n' "$(uname -s)" "$(uname -m)" "$arch"

# Exercise plain user delegation before making any change to the user slice.
guest /bin/bash -seu >&2 <<'GUEST'
systemctl --user is-active default.target
test -S "$XDG_RUNTIME_DIR/bus"
cat /sys/fs/cgroup/user.slice/user-1001.slice/user@1001.service/cgroup.controllers
GUEST
uv run --no-project --python 3.12 python -I -B skills/autshift/scripts/mac_guest.py \
    --limactl "$limactl" --instance "$instance" --systemd-user \
    --guest-dispatcher /opt/autshift/skills/autshift/scripts/dispatcher.py -- \
    check --cwd /opt/autshift --test tests/test_planning.py --cpu-percent 25 --memory-mib 256 |
    tee "$stage/check.json"
jq -e '.passed == true and .hard_limits == true and .count > 0 and .skipped == 0
       and .limit_mode == "linux_cgroup_v2"
       and .host_system == "Darwin" and .guest_system == "Linux"' "$stage/check.json"

# All privileged setup below runs inside this disposable guest. The process
# running the actual probe is the unprivileged Lima account. The SSH session
# and service share its user slice, whose cgroup.procs must permit migration.
guest /bin/bash -seu >&2 <<'GUEST'
slice=/sys/fs/cgroup/user.slice/user-1001.slice
sudo -n systemd-run --service-type=exec --unit=autshift-probe.service --uid=1001 \
    --slice=user-1001.slice --property=Delegate=yes --property=DelegateSubgroup=anchor \
    /usr/bin/sleep 600
root="$slice/autshift-probe.service"
[[ -d $root/anchor && -z $(cat "$root/cgroup.procs") ]]
printf '+cpu +memory\n' >"$root/cgroup.subtree_control"
sudo -n chown 1001 "$slice/cgroup.procs"
GUEST
uv run --no-project --python 3.12 python -I -B skills/autshift/scripts/mac_guest.py \
    --limactl "$limactl" --instance "$instance" --guest-probe /opt/autshift/tests/probe_limits.py \
    -- --cgroup-root /sys/fs/cgroup/user.slice/user-1001.slice/autshift-probe.service |
    tee "$stage/result.json"
jq -e '.passed == true and .unprivileged == true and .hard_limits == true
       and .limit_mode == "linux_cgroup_v2"
       and .host_system == "Darwin" and .guest_system == "Linux"' "$stage/result.json"
