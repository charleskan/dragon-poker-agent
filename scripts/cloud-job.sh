#!/bin/bash
# Deploy a manual Cloud Run job. Deployment itself never starts a phone.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${GCP_PROJECT:?Need a Google Cloud project id}"
: "${RUN_AS:?Need an existing job service account with access to the Clousd secret}"
job=drapo-observe
if [[ ${1:-} == --grassland ]]; then
  job=drapo-grassland
  shift
fi
if (( $# < 1 || $# > 4 )); then
  echo "Pass 1 to 4 Clousd device names" >&2
  exit 2
fi
args=run,--phone
for device in "$@"; do
  [[ "$device" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$ ]] || exit 2
  [[ ",$args," != *",$device,"* ]] || exit 2
  args="$args,$device"
done
seconds=120
extra=()
if [[ $job == drapo-grassland ]]; then
  : "${DRAPO_ROUTE_BUCKET:?Need a dedicated read-only profiles bucket}"
  [[ "$DRAPO_ROUTE_BUCKET" =~ ^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$ ]] || exit 2
  runs=${DRAPO_RUNS:-1}
  [[ "$runs" =~ ^([1-9]|1[0-9]|20)$ ]] || exit 2
  seconds=$((120+360*runs))
  route=/profiles
  if [[ -n ${DRAPO_ROUTE_PREFIX:-} ]]; then
    [[ "$DRAPO_ROUTE_PREFIX" =~ ^batch-[a-f0-9]{16}$ ]] || exit 2
    route="$route/$DRAPO_ROUTE_PREFIX"
  fi
  args="$args,--stream,--manage,--launch,--execute,--grassland,--route,$route/{phone}"
  args="$args,--runs,$runs,--seconds,$seconds,--idle,100,--limit,$((7+25*runs))"
  sp=${DRAPO_SP:-off}
  [[ "$sp" =~ ^(off|absolute|both)$ ]] || exit 2
  args="$args,--sp,$sp"
  extra+=("--add-volume=mount-path=/profiles,type=cloud-storage,bucket=$DRAPO_ROUTE_BUCKET,readonly=true")
else
  args="$args,--stream,--seconds,$seconds,--limit,20"
fi
gcloud run jobs deploy "$job" --source=. --project="$GCP_PROJECT" \
  --region=asia-northeast1 --service-account="$RUN_AS" --tasks=1 --parallelism=1 \
  --cpu=2 --memory=2Gi --max-retries=0 --task-timeout="$((seconds+1500))s" \
  --set-secrets=CLOUSD_API_KEY=clousd-api-key:latest --args="$args" ${extra[@]+"${extra[@]}"}
