#!/usr/bin/env bash
set -euo pipefail
umask 077
case "${1:-}" in
  plan) ;;
  apply) [[ ${EXPECTED_PLAN:-} =~ ^[0-9a-f]{64}$ ]] || { echo '缺少同一次執行的計劃摘要。'; exit 1; } ;;
  *) exit 2 ;;
esac
: "${GITHUB_SHA:?}" "${GITHUB_STEP_SUMMARY:?}" "${RUNNER_TEMP:?}" "${PROJECT_NUMBER:?}"
state=$(python3 state.py)
[[ $state == new || $state == existing ]] || exit 1
TF_VAR_release=$(python3 release.py)
export TF_VAR_release
unset STATE_TOKEN
plan="$RUNNER_TEMP/drapo.tfplan"

function review_plan() {
  local mode="$1" locking="$2"
  terraform init -input=false -lockfile=readonly
  terraform validate
  terraform plan -input=false -out="$plan" "$locking" -no-color
  terraform show -json "$plan" | python3 review.py "$mode"
}

# Even init can write an empty GCS state. Verify the first plan using the
# same local backend as preview before touching the remote backend on apply.
if [[ $state == new ]]; then
  preview=$(mktemp -d "$RUNNER_TEMP/drapo-preview.XXXXXXXX")
  for file in *.tf; do
    if [[ $file != backend.tf ]]; then cp "$file" "$preview/"; fi
  done
  cp -R .terraform.lock.hcl runtime review.py "$preview/"
  echo '首次計劃使用臨時空白狀態。核對成功後才會初始化遠端 state。' >> "$GITHUB_STEP_SUMMARY"
  if [[ $1 == plan ]]; then
    cd "$preview"
    review_plan plan -lock=false
    exit 0
  fi
  (cd "$preview" && review_plan verify -lock=false)
fi
if [[ $1 == apply ]]; then
  review_plan apply -lock-timeout=90s
  bash current-main.sh
  unset GH_TOKEN
  terraform apply -input=false -lock-timeout=90s -no-color "$plan"
  echo 'Terraform 已套用。沒有執行雲手機工作。' >> "$GITHUB_STEP_SUMMARY"
else
  review_plan plan -lock=false
fi
