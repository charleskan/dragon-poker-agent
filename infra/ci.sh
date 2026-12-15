#!/usr/bin/env bash
set -euo pipefail
umask 077
case "${1:-}" in
  plan)  locking=(-lock=false) ;;
  apply) locking=(-lock-timeout=90s)
    [[ ${APPROVAL:-} =~ ^[0-9a-f]{64}$ ]] || { echo '確認碼格式錯誤。'; exit 1; } ;;
  *) exit 2 ;;
esac
: "${GITHUB_SHA:?}" "${GITHUB_STEP_SUMMARY:?}" "${RUNNER_TEMP:?}" "${PROJECT_NUMBER:?}"
# The GCS backend writes an initial state when empty, which the plan role
# must never be allowed to do. Only a confirmed new bucket can use local preview.
state=$(python3 state.py)
unset STATE_TOKEN
[[ $state == new || $state == existing ]] || exit 1
if [[ $state == new && $1 == plan ]]; then
  preview=$(mktemp -d "$RUNNER_TEMP/drapo-preview.XXXXXXXX")
  for file in *.tf; do
    if [[ $file != backend.tf ]]; then cp "$file" "$preview/"; fi
  done
  cp -R .terraform.lock.hcl runtime release.json review.py "$preview/"
  cd "$preview"
  echo '首次預覽使用臨時空白狀態。確認部署先會建立遠端 state。' >> "$GITHUB_STEP_SUMMARY"
fi
terraform init -input=false -lockfile=readonly
terraform validate
plan="$RUNNER_TEMP/drapo.tfplan"
terraform plan -input=false -out="$plan" "${locking[@]}" -no-color
terraform show -json "$plan" | python3 review.py "$1"
if [[ $1 == apply ]]; then
  terraform apply -input=false -lock-timeout=90s -no-color "$plan"
  echo 'Terraform 已套用。此步驟沒有執行雲手機工作。' >> "$GITHUB_STEP_SUMMARY"
fi
