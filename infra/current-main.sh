#!/usr/bin/env bash
# A queued run or manual rerun must not roll Production back to an older commit.
set -euo pipefail
[[ ${GITHUB_SHA:-} =~ ^[0-9a-f]{40}$ ]] || exit 1
tip=$(gh api repos/charleskan/dragon-poker-agent/branches/main --jq '.commit.sha')
if [[ "$tip" != "$GITHUB_SHA" ]]; then
  echo 'main 已有其他版本，停止處理舊版本。' >&2
  exit 1
fi
