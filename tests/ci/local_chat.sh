#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run only on a fresh public GitHub-hosted runner. No account or API keys.
set -euo pipefail
test "$GITHUB_ACTIONS" = true
test "$RUNNER_ENVIRONMENT" = github-hosted
test "$RUNNER_ARCH" = "$1"
lab=$(mktemp -d "$RUNNER_TEMP/autshift-chat.XXXXXX")
export OLLAMA_HOST=127.0.0.1:11434 OLLAMA_MODELS="$lab/models" OLLAMA_CONTEXT_LENGTH=8192
export OLLAMA_NO_CLOUD=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_KEEP_ALIVE=10m
case "$RUNNER_OS/$RUNNER_ARCH" in
  macOS/ARM64|macOS/X64)
    file=ollama-darwin.tgz
    digest=9398294c675959cbe0e01aa87682dc01efd36a38d307eaa7ce1ba4bae040ab3c ;;
  Linux/ARM64)
    file=ollama-linux-arm64.tar.zst
    digest=9be76f2e6c315b9d60b4a4bdcf6620e91bb742ab238f0daffb71a4c8e110aaaa ;;
  *) exit 2 ;;
esac
curl -fsSL --retry 2 --max-time 240 -o "$lab/$file" "https://github.com/ollama/ollama/releases/download/v0.40.26/$file"
echo "$digest  $lab/$file" | shasum -a 256 -c -
tar -xf "$lab/$file" -C "$lab"
ollama="$lab/ollama"
if [[ ! -x "$ollama" ]]; then ollama="$lab/bin/ollama"; fi
test -x "$ollama"
"$ollama" serve > "$lab/inference.log" 2>&1 &
inference=$!
trap 'kill "$inference" 2>/dev/null || true' EXIT
for n in {1..50}; do
  if curl -fsS http://127.0.0.1:11434/api/version; then break; fi
  sleep 1
done
kill -0 "$inference"
"$ollama" pull qwen2.5-coder:1.5b > "$lab/pull.log" 2>&1 || { tail -c 400 "$lab/pull.log"; exit 1; }
"$ollama" list
"$ollama" list | grep -q 'd7372fd82851'
npm install --prefix "$lab/cli" --no-audit --no-fund --ignore-scripts @openai/codex@0.159.3
codex="$lab/cli/node_modules/.bin/codex"
"$codex" --version
arch=$(uname -m)
if [[ "$arch" = aarch64 ]]; then arch=arm64; fi
if [[ "$RUNNER_ARCH" = ARM64 ]]; then test "$arch" = arm64; else test "$arch" = x86_64; fi
if [[ "$RUNNER_OS" = macOS ]]; then
  uv run --offline --python 3.12 python -I -B tests/live_local_codex.py --live --portable --codex "$codex" --expect-arch "$arch"
else
  bash tests/ci/delegated.sh tests/live_local_codex.py --live --codex "$codex" --expect-arch "$arch"
fi
