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

if [[ ${1:-} != setup && ${1:-} != budget ]]; then
  echo '在 Google Cloud Shell 執行 bash bootstrap.sh setup 設定 GitHub 授權，或用 bash bootstrap.sh budget 單獨設定電郵提醒。'
  exit 0
fi
number=$(cloud projects describe "$project" --format='value(projectNumber)')
[[ $number =~ ^[0-9]+$ ]] || stop '找不到專案編號。'
[[ $(cloud billing projects describe "$project" --format='value(billingEnabled)') =~ ^[Tt]rue$ ]] || stop '請先核對獨立專案嘅計費設定。'
if [[ $1 == budget ]]; then
  account=$(cloud billing projects describe "$project" --format='value(billingAccountName)')
  [[ $account =~ ^billingAccounts/[A-Za-z0-9-]+$ ]] || stop '找不到專案連結嘅計費帳戶。'
  currency=$(cloud billing accounts describe "${account#billingAccounts/}" --format='value(currencyCode)' || true)
  if [[ -z $currency ]]; then
    # Project owners may have project budget access without billing account read access.
    read -r -p '未能讀取帳單幣別。請按帳單輸入 USD 或 HKD，Google 會核對幣別：' currency
  fi
  case "$currency" in
    USD) step=5 ;;
    HKD) step=39 ;; # Fixed approximation, not a live FX conversion.
    *) stop '只支援 USD 或 HKD，未建立預算。' ;;
  esac
  echo "將啟用 Cloud Billing Budget API。每月扣除抵免後支出達 ${currency} ${step}、$((2*step))、$((4*step))、$((6*step)) 時提醒。"
  echo "只寄電郵畀 $project 所有 Project Owner，唔會停止服務或更改 GitHub 權限。"
fi
echo "將修改 ${project}（${number}），步驟 ${1}。請確認呢個係獨立嘅 Drapo 專案。"
read -r -p '輸入完整 Project ID 確認，其他輸入會取消：' answer
[[ $answer == "$project" ]] || stop '已取消。'

if [[ $1 == budget ]]; then
  cloud services enable billingbudgets.googleapis.com
  # The REST API supports project-owner recipients and project-scoped listing.
  # Keep this a single upload for Cloud Shell. Never pass a token on the command line.
  python3 - "$project" "$number" "$account" "$currency" "$step" <<'PY'
import json
import math
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

project, number, account, currency, step = sys.argv[1:]
scope = "projects/" + number
endpoint = f"https://billingbudgets.googleapis.com/v1/{account}/budgets"
token = subprocess.check_output(
    ["gcloud", "--project=" + project, "--quiet", "auth", "print-access-token"], text=True
).strip()
fractions = [i / 6 for i in (1, 2, 4, 6)]
budget = {
    "displayName": f"Drapo monthly email ({project})",
    "budgetFilter": {"projects": [scope], "calendarPeriod": "MONTH",
                     "creditTypesTreatment": "INCLUDE_ALL_CREDITS"},
    "amount": {"specifiedAmount": {"currencyCode": currency, "units": str(6 * int(step))}},
    "thresholdRules": [{"thresholdPercent": p, "spendBasis": "CURRENT_SPEND"} for p in fractions],
    "notificationsRule": {"enableProjectLevelRecipients": True, "disableDefaultIamRecipients": True},
}


def request(url, body=None):
    headers = {"Authorization": "Bearer " + token, "X-Goog-User-Project": project,
               "Content-Type": "application/json"}
    req = Request(url, headers=headers, data=json.dumps(body).encode() if body else None)
    # Enabling the API can take a moment. Retry only reads, never a creation.
    for delay in (3, 6, 12, 0):
        try:
            with urlopen(req, timeout=30) as response:
                return json.load(response)
        except HTTPError as error:
            try:
                info = json.load(error).get("error", {})
            except ValueError:
                info = {}
            if body is None and delay and any(
                    d.get("reason") == "SERVICE_DISABLED" for d in info.get("details", [])):
                time.sleep(delay)
                continue
            sys.exit(f"Google Budget API 回應 {error.code}，未能確認設定。{info.get('message', error.reason)}")
        except (URLError, TimeoutError, ValueError):
            sys.exit("未能確認設定。請稍後重跑，腳本會先檢查現有預算。")


def matches(item):
    filt = item.get("budgetFilter", {})
    money = item.get("amount", {}).get("specifiedAmount", {})
    mail = item.get("notificationsRule", {})
    rules = item.get("thresholdRules", [])
    return (
        item.get("displayName") == budget["displayName"] and "spendCap" not in item
        and filt.get("projects") in ([scope], ["projects/" + project])
        and filt.get("calendarPeriod", "MONTH") == "MONTH"
        and filt.get("creditTypesTreatment", "INCLUDE_ALL_CREDITS") == "INCLUDE_ALL_CREDITS"
        and not any(filt.get(k) for k in ("services", "labels", "subaccounts", "resourceAncestors", "customPeriod"))
        and money.get("currencyCode") == currency and money.get("units") == str(6 * int(step))
        and not money.get("nanos") and mail.get("enableProjectLevelRecipients") is True
        and mail.get("disableDefaultIamRecipients") is True
        and not mail.get("pubsubTopic") and not mail.get("monitoringNotificationChannels")
        and len(rules) == len(fractions)
        and all(r.get("spendBasis", "CURRENT_SPEND") == "CURRENT_SPEND" for r in rules)
        and all(math.isclose(a, b, abs_tol=1e-7)
                for a, b in zip(sorted(r.get("thresholdPercent", -1) for r in rules), fractions))
    )


query = {"scope": scope}
found = []
while True:
    page = request(endpoint + "?" + urlencode(query))
    found.extend(b for b in page.get("budgets", []) if b.get("displayName") == budget["displayName"])
    if not page.get("nextPageToken"):
        break
    query["pageToken"] = page["nextPageToken"]
if found:
    if len(found) != 1 or not matches(found[0]):
        sys.exit("有同名預算但設定不同或重複。請檢查 Budgets & alerts，現有預算未改動。")
    print("已確認現有電郵提醒設定，毋須重複建立。")
else:
    if not matches(request(endpoint, budget)):
        sys.exit("Google 已接受建立要求，但回傳設定不符。請檢查 Budgets & alerts。")
    print("已建立並核對 Drapo 每月電郵提醒。")
PY
  exit 0
fi

[[ $number == 481892049079 ]] || stop 'Drapo 專案編號不符，已取消。'
cloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com aiplatform.googleapis.com \
  run.googleapis.com artifactregistry.googleapis.com storage.googleapis.com secretmanager.googleapis.com
if ! cloud storage buckets describe "$bucket" >/dev/null 2>&1; then
  cloud storage buckets create "$bucket" --location="$region" --uniform-bucket-level-access --public-access-prevention
fi
[[ $(cloud storage buckets describe "$bucket" --raw --format='value(projectNumber)') == "$number" ]] || stop 'State bucket 所屬專案錯誤。'
cloud storage buckets update "$bucket" --uniform-bucket-level-access --public-access-prevention --versioning

# Terraform and state creation run only on the CI runner.
for name in plan apply publish web worker; do
  cloud iam service-accounts describe "$(email "$name")" >/dev/null 2>&1 ||
    cloud iam service-accounts create "drapo-$name" --display-name="Drapo $name"
done
read_permissions='resourcemanager.projects.get,serviceusage.services.use,run.services.get,run.jobs.get,run.operations.get,artifactregistry.tags.get,secretmanager.versions.get'
write_permissions='artifactregistry.repositories.downloadArtifacts,run.jobs.create,run.jobs.update,run.services.create,run.services.update'
function ci_role() {
  local name="$1" role="drapo_$1"
  if ! cloud iam roles describe "$role" >/dev/null 2>&1; then
    cloud iam roles create "$role" --title="Drapo $name" --permissions="$2" --stage=GA >/dev/null
  else
    cloud iam roles update "$role" --permissions="$2" --stage=GA >/dev/null
  fi
  cloud projects add-iam-policy-binding "$project" --condition=None \
    --member="serviceAccount:$(email "$name")" --role="projects/$project/roles/$role" >/dev/null
  cloud storage buckets add-iam-policy-binding "$bucket" \
    --member="serviceAccount:$(email "$name")" --role="roles/storage.$3" >/dev/null
}
ci_role plan "$read_permissions" objectViewer
ci_role apply "$read_permissions,$write_permissions" objectAdmin

# These owner-managed resources must exist before CI builds or resolves a release.
if ! cloud artifacts repositories describe drapo --location="$region" >/dev/null 2>&1; then
  cloud artifacts repositories create drapo --location="$region" --repository-format=docker --immutable-tags
fi
[[ $(cloud artifacts repositories describe drapo --location="$region" --format='value(format)') == DOCKER ]] ||
  stop '請核對 drapo Docker 倉庫。'
[[ $(cloud artifacts repositories describe drapo --location="$region" --format='value(dockerConfig.immutableTags)') =~ ^[Tt]rue$ ]] ||
  stop 'drapo 倉庫必須啟用 immutable tags，未更改現有標籤。'
cloud artifacts repositories add-iam-policy-binding drapo --location="$region" \
  --member="serviceAccount:$(email publish)" --role=roles/artifactregistry.writer >/dev/null
for key in database-url django-secret clousd-api-key initial-admin google-play; do
  cloud secrets describe "drapo-$key" >/dev/null 2>&1 ||
    cloud secrets create "drapo-$key" --replication-policy=automatic
done

# Only the apply identity can attach the runtime identities.
for identity in web worker; do
  cloud iam service-accounts add-iam-policy-binding "$(email "$identity")" \
    --member="serviceAccount:$(email apply)" --role=roles/iam.serviceAccountUser >/dev/null
done

# Runtime identities read only the secrets attached to their own component.
for pair in web:django-secret web:database-url web:initial-admin worker:database-url worker:clousd-api-key worker:google-play; do
  identity=${pair%%:*}
  key="drapo-${pair#*:}"
  cloud secrets add-iam-policy-binding "$key" --role=roles/secretmanager.secretAccessor \
    --member="serviceAccount:$(email "$identity")" >/dev/null
done

# Admins submit the dedicated account through Drapo. Web can add versions to
# this single secret but cannot fetch any Google Play credentials back.
cloud secrets add-iam-policy-binding drapo-google-play --role=roles/secretmanager.secretVersionAdder \
  --member="serviceAccount:$(email web)" >/dev/null

# Vertex uses the worker's ambient service account. No Gemini key in GitHub or Secret Manager.
vision_permissions=aiplatform.endpoints.predict,serviceusage.services.use
if cloud iam roles describe drapo_vision >/dev/null 2>&1; then
  cloud iam roles update drapo_vision --permissions="$vision_permissions" --stage=GA >/dev/null
else
  cloud iam roles create drapo_vision --title='Drapo menu classification' \
    --permissions="$vision_permissions" --stage=GA >/dev/null
fi
cloud projects add-iam-policy-binding "$project" --condition=None \
  --member="serviceAccount:$(email worker)" --role="projects/$project/roles/drapo_vision" >/dev/null

# Dedicated project: only drapo-worker belongs here. No overrides, no job updates.
cloud iam roles describe drapo_dispatch >/dev/null 2>&1 ||
  cloud iam roles create drapo_dispatch --title='Drapo worker dispatch' --permissions=run.jobs.run --stage=GA >/dev/null
cloud projects add-iam-policy-binding "$project" --condition=None \
  --member="serviceAccount:$(email web)" --role="projects/$project/roles/drapo_dispatch" >/dev/null

pools=(iam workload-identity-pools)
cloud "${pools[@]}" describe "$pool" --location=global >/dev/null 2>&1 ||
  cloud "${pools[@]}" create "$pool" --location=global --display-name='Drapo GitHub Actions'
# Only the owner's main deployments. A job without a deployment environment
# receives the read-only stage. PR checks never request an ID token.
wf="$repo/.github/workflows/drapo-apply.yml@refs/heads/main"
cond="assertion.repository_id=='1497098712' && assertion.repository_owner_id=='71898304' && assertion.actor_id=='71898304'"
cond+=" && assertion.ref=='refs/heads/main' && assertion.event_name in ['push','workflow_dispatch']"
cond+=" && assertion.workflow_ref=='$wf'"
mapping="google.subject=assertion.sub,attribute.stage=assertion.sub.endsWith(':environment:drapo-publish')?'publish':(assertion.sub.endsWith(':environment:drapo-apply')?'apply':'plan')"
provider=(github --location=global --workload-identity-pool="$pool")
op=create-oidc
if cloud "${pools[@]}" providers describe "${provider[@]}" >/dev/null 2>&1; then op=update-oidc; fi
cloud "${pools[@]}" providers "$op" "${provider[@]}" --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping="$mapping" --attribute-condition="$cond" >/dev/null
for name in plan apply publish; do
  cloud iam service-accounts add-iam-policy-binding "$(email "$name")" --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$pool/attribute.stage/$name" >/dev/null
done
echo 'GitHub 授權設定完成。請保留與以下路徑相符的 Actions Variable GCP_WIF_PROVIDER。'
echo "projects/$number/locations/global/workloadIdentityPools/$pool/providers/github"
