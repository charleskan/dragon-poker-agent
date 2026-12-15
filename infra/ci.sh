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
terraform init -input=false -lockfile=readonly
terraform validate
plan="$RUNNER_TEMP/drapo.tfplan"
terraform plan -input=false -out="$plan" "${locking[@]}" -no-color
terraform show -json "$plan" | python3 review.py "$1"
if [[ $1 == apply ]]; then
  terraform apply -input=false -lock-timeout=90s -no-color "$plan"
  echo 'Terraform 已套用。此步驟沒有執行雲手機工作。' >> "$GITHUB_STEP_SUMMARY"
fi
