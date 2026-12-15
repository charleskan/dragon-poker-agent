#!/bin/bash
# Run the same worker image locally. Never pass credential values in command
# arguments, Docker environment variables, or the Docker build context.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
[[ $# -ge 1 && $# -le 2 && "$1" =~ ^Drapo\ JP\ [0-9a-f]{16}$ ]] || {
  echo '請提供完整 Drapo JP 預留標籤。' >&2
  exit 1
}
label="$1"
mode="${2:---local-env}"
opts=()
args=()
case "$mode" in
  --local-env|--check-only)
    git check-ignore -q .env || { echo '.env 必須由 Git 排除。' >&2; exit 1; }
    python3 -I -S -B scripts/play_env.py
    opts+=(--mount "type=bind,src=$PWD/.env,dst=/run/drapo-play.env,readonly")
    args+=("$mode")
    ;;
  --prompt)
    args=()
    ;;
  *) echo '只支援 --check-only、--local-env 或 --prompt。' >&2; exit 1 ;;
esac
if [[ "$mode" != --check-only ]]; then
  [[ -t 0 && -t 1 ]] || { echo '請在互動終端機執行。' >&2; exit 1; }
  opts+=(-it)
fi
image=$(docker build --platform linux/amd64 --quiet -f Dockerfile.cloud .)
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo '未取得已核對的 Worker 映像。' >&2; exit 1; }
exec /usr/bin/caffeinate -i docker run --rm --platform linux/amd64 \
  --log-driver none --read-only --cap-drop=ALL --security-opt=no-new-privileges \
  --user "$(id -u):$(id -g)" --tmpfs /tmp:rw,nosuid,size=256m \
  --mount "type=bind,src=$PWD/scripts/verify_play.py,dst=/app/scripts/verify_play.py,readonly" \
  --mount "type=bind,src=$PWD/scripts/play_env.py,dst=/app/scripts/play_env.py,readonly" \
  "${opts[@]}" --entrypoint python "$image" -m scripts.verify_play "$label" ${args[@]+"${args[@]}"}
