#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Optional ONE-OFF step before bash tests/ci/lima_probe.sh on macos-26-intel.
# This deliberately pins the formula checkout for the rest of a disposable job.
# Use a fresh hosted runner, checkout with persist-credentials disabled, and setup-uv.
set -euo pipefail

if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ||
      ${RUNNER_OS:-} != macOS || ${RUNNER_ARCH:-} != X64 ||
      $(uname -s) != Darwin || $(uname -m) != x86_64 ||
      $(sw_vers -productVersion) != 26.* || $EUID == 0 ]]; then
    echo "Requires a fresh GitHub-hosted Intel macOS 26 runner." >&2
    exit 2
fi

# Public upstream versions chosen by Lima CI for its Intel macOS runners.
# https://github.com/lima-vm/lima/pull/6000/files
# https://github.com/Homebrew/homebrew-core/blob/4851c1f19466880a685aafb3241e4b20328a0c72/Formula/q/qemu.rb
brew_commit=b8443ca5951c6e793802490f83ebfab3c45aa338  # 7.0.19
core_commit=4851c1f19466880a685aafb3241e4b20328a0c72
digest=a70a4e6a0e5803fe49e462f0ceab5f1c4c55247836ddb1807d113264897076dd
export HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_ANALYTICS=1
export GIT_TERMINAL_PROMPT=0

repo=$(brew --repository)
core="$repo/Library/Taps/homebrew/homebrew-core"
if [[ $repo != /usr/local/Homebrew || $(brew --prefix) != /usr/local ||
      ! -d "$repo/.git" || -e "$core" || -L "$core" ||
      -n $(git -C "$repo" status --porcelain --untracked-files=no) ]]; then
    echo "Expected a clean default Intel Homebrew installation without a local core tap." >&2
    exit 2
fi

# Only fetch public repositories. Never delete or overwrite a pre-existing tap.
git -C "$repo" -c credential.helper= fetch -q --no-tags --depth=1 \
    https://github.com/Homebrew/brew.git refs/tags/7.0.19
[[ $(git -C "$repo" rev-parse 'FETCH_HEAD^{commit}') == "$brew_commit" ]]
git -C "$repo" checkout -q --detach "$brew_commit"
mkdir -p "$repo/Library/Taps/homebrew"
mkdir "$core"
git -C "$core" init -q
git -C "$core" remote add origin https://github.com/Homebrew/homebrew-core.git
git -C "$core" -c credential.helper= fetch -q --no-tags --depth=1 origin "$core_commit"
[[ $(git -C "$core" rev-parse 'FETCH_HEAD^{commit}') == "$core_commit" ]]
git -C "$core" checkout -q --detach "$core_commit"
export HOMEBREW_NO_INSTALL_FROM_API=1

# The macOS collector accepts an older bottle on the same architecture.
# https://github.com/Homebrew/brew/blob/b8443ca5951c6e793802490f83ebfab3c45aa338/Library/Homebrew/extend/os/mac/utils/bottles.rb#L27-L58
brew --version
brew info --json=v2 qemu | jq -e --arg sha "$digest" '
    .formulae[0] | .versions.stable == "11.1.0" and .bottle.stable.files.sonoma.sha256 == $sha
' >/dev/null
brew fetch --bottle-tag=sonoma qemu
bottle=$(brew --cache --bottle-tag=sonoma qemu)
[[ -f $bottle ]]
printf '%s  %s\n' "$digest" "$bottle" | shasum -a 256 -c -
brew install qemu
brew info --json=v2 qemu | jq -e '
    any(.formulae[0].installed[]; .version == "11.1.0" and .poured_from_bottle == true)
' >/dev/null
qemu-img --version
qemu-system-aarch64 --version
qemu-system-aarch64 -accel help | grep -Fx tcg
