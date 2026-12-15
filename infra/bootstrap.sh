#!/usr/bin/env bash
# Owner only. Run this reviewed file directly in Google Cloud Shell, never in CI.
set -euo pipefail
umask 077
project=drapo-prod-12345
region=asia-northeast1
pool=drapo-actions
repo=charleskan/dragon-poker-agent
bucket="gs://$project-terraform"
function cloud() { gcloud --project="$project" --quiet "$@"; }
function email() { printf 'drapo-%s@%s.iam.gserviceaccount.com' "$1" "$project"; }
function stop() { printf '%s\n' "$*" >&2; exit 1; }

if [[ ${1:-} != setup ]]; then
  echo '在 Google Cloud Shell 執行 bash bootstrap.sh setup 即可設定 GitHub 授權。'
  exit 0
fi
number=$(cloud projects describe "$project" --format='value(projectNumber)')
[[ $number =~ ^[0-9]+$ ]] || stop '找不到專案編號。'
[[ $(cloud billing projects describe "$project" --format='value(billingEnabled)') =~ ^[Tt]rue$ ]] || stop '請先核對獨立專案嘅計費設定。'
echo "將修改 $project（$number），步驟 $1。請確認呢個係獨立嘅 Drapo 專案。"
read -r -p '輸入完整 Project ID 確認，其他輸入會取消：' answer
[[ $answer == "$project" ]] || stop '已取消。'

cloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
  run.googleapis.com artifactregistry.googleapis.com storage.googleapis.com secretmanager.googleapis.com
if ! cloud storage buckets describe "$bucket" >/dev/null 2>&1; then
  cloud storage buckets create "$bucket" --location="$region" --uniform-bucket-level-access --public-access-prevention
fi
[[ $(cloud storage buckets describe "$bucket" --raw --format='value(projectNumber)') == "$number" ]] || stop 'State bucket 所屬專案錯誤。'
cloud storage buckets update "$bucket" --uniform-bucket-level-access --public-access-prevention --versioning

# Seed a brand-new empty backend before the read-only plan job runs.
# Only a literal backend block is evaluated with the owner's credentials.
if ! cloud storage objects describe "$bucket/prod/default.tfstate" >/dev/null 2>&1; then
  temp=$(mktemp -d)
  export TF_WORKSPACE=default
  unset TF_DATA_DIR TF_CLI_ARGS TF_CLI_ARGS_init
  printf '%s\n' 'terraform {' '  backend "gcs" {' '    bucket = "drapo-prod-12345-terraform"' '    prefix = "prod"' '  }' '}' >"$temp/main.tf"
  terraform -chdir="$temp" init -input=false
  terraform -chdir="$temp" state pull >/dev/null
  cloud storage objects describe "$bucket/prod/default.tfstate" >/dev/null
fi

for name in plan apply web worker; do
  cloud iam service-accounts describe "$(email "$name")" >/dev/null 2>&1 ||
    cloud iam service-accounts create "drapo-$name" --display-name="Drapo $name"
done
read_permissions='resourcemanager.projects.get,serviceusage.services.use,run.services.get,run.jobs.get,run.operations.get,storage.buckets.get,artifactregistry.repositories.get,secretmanager.secrets.get'
write_permissions='artifactregistry.repositories.create,storage.buckets.create,secretmanager.secrets.create,artifactregistry.repositories.downloadArtifacts,run.jobs.create,run.jobs.update,run.services.create,run.services.update'
function ci_role() {
  local name="$1" role="drapo_$1"
  if ! cloud iam roles describe "$role" >/dev/null 2>&1; then
    cloud iam roles create "$role" --title="Drapo $name" --permissions="$2" --stage=GA >/dev/null
  fi
  cloud projects add-iam-policy-binding "$project" --condition=None \
    --member="serviceAccount:$(email "$name")" --role="projects/$project/roles/$role" >/dev/null
  cloud storage buckets add-iam-policy-binding "$bucket" \
    --member="serviceAccount:$(email "$name")" --role="roles/storage.$3" >/dev/null
}
ci_role plan "$read_permissions" objectViewer
ci_role apply "$read_permissions,$write_permissions" objectAdmin

# Runtime identities can only be attached by the manually approved deployer.
for identity in web worker; do
  cloud iam service-accounts add-iam-policy-binding "$(email "$identity")" \
    --member="serviceAccount:$(email apply)" --role=roles/iam.serviceAccountUser >/dev/null
done

# Grant access by future resource name without giving GitHub IAM policy write access.
for pair in web:django-secret web:database-url worker:database-url worker:clousd-api-key; do
  identity=${pair%%:*}
  key="drapo-${pair#*:}"
  base="projects/$number/secrets/$key"
  cloud projects add-iam-policy-binding "$project" --role=roles/secretmanager.secretAccessor \
    --member="serviceAccount:$(email "$identity")" \
    --condition="title=$identity-$key,expression=resource.name=='$base' || resource.name.startsWith('$base/versions/')" >/dev/null
done
base="projects/_/buckets/$project-profiles"
cloud projects add-iam-policy-binding "$project" --role=roles/storage.objectViewer \
  --member="serviceAccount:$(email worker)" \
  --condition="title=drapo-profiles,expression=resource.name=='$base' || resource.name.startsWith('$base/objects/')" >/dev/null

# Dedicated project: only drapo-worker belongs here. No overrides, no job updates.
cloud iam roles describe drapo_dispatch >/dev/null 2>&1 ||
  cloud iam roles create drapo_dispatch --title='Drapo worker dispatch' --permissions=run.jobs.run --stage=GA >/dev/null
cloud projects add-iam-policy-binding "$project" --condition=None \
  --member="serviceAccount:$(email web)" --role="projects/$project/roles/drapo_dispatch" >/dev/null

pools=(iam workload-identity-pools)
cloud "${pools[@]}" describe "$pool" --location=global >/dev/null 2>&1 ||
  cloud "${pools[@]}" create "$pool" --location=global --display-name='Drapo GitHub Actions'
# Trust only the owner's manual dispatches on main in the original repository.
wf="$repo/.github/workflows/drapo"
cond="assertion.repository_id=='1497098712' && assertion.repository_owner_id=='71898304' && assertion.actor_id=='71898304'"
cond+=" && assertion.event_name=='workflow_dispatch' && assertion.ref=='refs/heads/main'"
cond+=" && assertion.workflow_ref in ['$wf-plan.yml@refs/heads/main','$wf-apply.yml@refs/heads/main']"
mapping="google.subject=assertion.sub,attribute.stage=assertion.workflow_ref=='$wf-apply.yml@refs/heads/main'?'apply':'plan'"
provider=(github --location=global --workload-identity-pool="$pool")
op=create-oidc
if cloud "${pools[@]}" providers describe "${provider[@]}" >/dev/null 2>&1; then op=update-oidc; fi
cloud "${pools[@]}" providers "$op" "${provider[@]}" --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping="$mapping" --attribute-condition="$cond" >/dev/null
for name in plan apply; do
  cloud iam service-accounts add-iam-policy-binding "$(email "$name")" --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$pool/attribute.stage/$name" >/dev/null
done
echo '完成。到 https://github.com/charleskan/dragon-poker-agent/settings/variables/actions 新增 GCP_WIF_PROVIDER'
echo "projects/$number/locations/global/workloadIdentityPools/$pool/providers/github"
