"""One-time, owner-run provisioning. Stdlib + gcloud only, never imported by CI deployments."""
import getpass
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import warnings
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PROJECT = "drapo-prod-12345"
NUMBER = "481892049079"
REGION = "aws-ap-southeast-1"
DATABASE = "drapo"
ROLE = "drapo_owner"
NEON = "https://console.neon.tech/api/v2"
GENERATED_KEYS = {"drapo-django-secret": 64, "drapo-initial-admin": 32}
OPENROUTER = "drapo-openrouter-key"
LOOKUP = "drapo-transfer-lookup-key"
KEYS = ("drapo-database-url", "drapo-clousd-api-key", *GENERATED_KEYS, OPENROUTER, LOOKUP)
# Replaced only by the local, single-file Cloud Shell packager.
BOOTSTRAP = None


class SetupError(Exception):
    """Only fixed, non-sensitive diagnostics are displayed."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise SetupError("Neon API 要求轉址，已停止。")


def neon(token, path, *, data=None, query=None):
    url = NEON + path + ("?" + urlencode(query) if query else "")
    req = Request(url, headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                  data=None if data is None else json.dumps(data).encode())
    try:
        with build_opener(NoRedirect).open(req, timeout=40) as response:
            return json.load(response)
    except HTTPError as e:
        raise SetupError(f"Neon API 回覆 HTTP {e.code}。請核對個人 API Key、Free 組織及權限。") from None
    except (TimeoutError, URLError, ValueError):
        raise SetupError("Neon 未能確認結果。請先核對 Neon Console 內的專案，重跑會先檢查已有項目。") from None


def choose_org(token):
    orgs = neon(token, "/users/me/organizations")["organizations"]
    free = [o for o in orgs if o["plan"].lower() == "free"]
    if not free:
        raise SetupError("沒有可用的 Neon Free 組織。未建立任何收費專案。")
    for i, org in enumerate(free, 1):
        print(f"{i}. {ascii(org['name'])} ({org['id']})")
    index = "1" if len(free) == 1 else input("請選擇 Neon Free 組織編號：").strip()
    if not index.isdigit() or not 1 <= int(index) <= len(free):
        raise SetupError("未選擇組織。")
    org = free[int(index) - 1]["id"]
    if not re.fullmatch("[a-z0-9-]{1,60}", org):
        raise SetupError("Neon 組織 ID 格式不符。")
    return org


def projects(token, org):
    query = {"org_id": org, "search": PROJECT, "limit": 400}
    rows = []
    seen = set()
    while True:
        page = neon(token, "/projects", query=query)
        if page.get("unavailable_project_ids"):
            raise SetupError("Neon 專案清單不完整，請稍後重跑。")
        rows.extend(p for p in page["projects"] if p["name"] == PROJECT)
        pagination = page.get("pagination") or {}
        cursor = pagination.get("cursor") or pagination.get("next")
        if not cursor or not page["projects"]:
            break
        if cursor in seen:
            raise SetupError("無法核對 Neon 專案清單。")
        seen.add(cursor)
        query["cursor"] = cursor
    if len(rows) > 1:
        raise SetupError("同一個組織有多個同名專案，沒有改動。")
    return rows


def database_url(token):
    org = choose_org(token)
    rows = projects(token, org)
    if rows:
        project = rows[0]
    else:
        result = neon(token, "/projects", data={"project": {
            "name": PROJECT, "org_id": org, "region_id": REGION, "pg_version": 17,
            "branch": {"database_name": DATABASE, "role_name": ROLE},
            "default_endpoint_settings": {"autoscaling_limit_min_cu": 0.25, "autoscaling_limit_max_cu": 0.25},
        }})
        project = result["project"]
    ident = project["id"]
    if (project.get("org_id", org) != org or project["name"] != PROJECT or project["region_id"] != REGION
            or not re.fullmatch(r"[a-z0-9-]+", ident)):
        raise SetupError("Neon 專案、組織或區域不符，沒有儲存連線資料。")
    # org_id is optional in the response. In its absence require the same project
    # in the organization-scoped search before storing the generated connection.
    if not rows and not project.get("org_id"):
        if [p["id"] for p in projects(token, org)] != [ident]:
            raise SetupError("未能核對 Neon 專案所屬組織，請稍後重跑。")
    if rows:
        print(f"發現同名 Neon 專案 {ident}。只可繼續使用這次設定建立的專用資料庫。")
        if input("如確定要沿用，請輸入上面顯示的 Neon 專案 ID：").strip() != ident:
            raise SetupError("已取消。")
        uri = neon(token, f"/projects/{ident}/connection_uri",
                   query={"database_name": DATABASE, "role_name": ROLE, "pooled": "false"})["uri"]
    elif result.get("connection_uris"):
        uri = result["connection_uris"][0]["connection_uri"]
    else:
        uri = neon(token, f"/projects/{ident}/connection_uri",
                   query={"database_name": DATABASE, "role_name": ROLE, "pooled": "false"})["uri"]
    parsed = urlsplit(uri)
    if not (parsed.scheme in ("postgres", "postgresql") and parsed.username == ROLE and parsed.password
            and parsed.hostname and parsed.hostname.endswith(".neon.tech") and not parsed.fragment
            and not parsed.hostname.split(".")[0].endswith("-pooler")
            and parsed.path == "/" + DATABASE and parsed.port in (None, 5432)):
        raise SetupError("Neon 回傳的資料庫或連線格式不符。")
    print("已核對 Neon Free 新加坡專案及資料庫。")
    # Only retain the server-provided address and credentials. Pin TLS in both clients.
    return parsed._replace(scheme="postgresql", query="sslmode=verify-full&channel_binding=require").geturl()


def gcloud(*args, value=None):
    """Secret bytes use stdin only. Never include service output in an exception."""
    result = subprocess.run(["gcloud", "--project=" + PROJECT, "--quiet", *args],
                            input=value, capture_output=True, text=True)
    if result.returncode:
        raise SetupError(f"Google Cloud 指令 {' '.join(args[:3])} 未成功。請核對專案、權限及 API 後重跑。")
    return result.stdout.strip()


def missing_versions():
    # Reruns never add a newer version over an existing, disabled or destroyed secret.
    missing = []
    for key in KEYS:
        versions = json.loads(gcloud("secrets", "versions", "list", key, "--format=json(name,state)"))
        if not isinstance(versions, list):
            raise SetupError("無法確認 Secret 版本。")
        if not versions:
            missing.append(key)
        elif max(versions, key=lambda v: int(v["name"].rsplit("/", 1)[-1]))["state"] != "ENABLED":
            raise SetupError(f"{key} 最新版本未啟用。請自行核對，腳本不會覆寫。")
    return missing


def save(key, value):
    if not value or "\n" in value or "\r" in value:
        raise SetupError("密鑰格式不正確。")
    gcloud("secrets", "versions", "add", key, "--data-file=-", "--format=none", value=value)
    print("已新增密鑰版本", key)


def prompt(label):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(label).strip()
        except getpass.GetPassWarning:
            raise SetupError("終端機無法隱藏輸入，已停止。") from None


def provision():
    missing = missing_versions()
    if KEYS[0] in missing:
        print("請在 https://console.neon.tech/app/settings/api-keys 建立臨時 Personal API Key。")
        print("這把 key 只用於本次 Neon 設定，不存入 GCP 或 GitHub。完成後請撤銷。")
        token = prompt("Neon Personal API Key（隱藏輸入）：")
        if not token:
            raise SetupError("未提供 Neon API Key。")
        try:
            save(KEYS[0], database_url(token))
        finally:
            del token
            print("Neon 步驟已結束，請在 Neon Console 撤銷剛才的臨時 API Key。")
    if KEYS[1] in missing:
        save(KEYS[1], prompt("Clousd API Key（隱藏輸入）："))
    if OPENROUTER in missing:
        api_key = prompt("OpenRouter API Key（隱藏輸入）：")
        if not re.fullmatch(r"[!-~]+", api_key):
            raise SetupError("請核對 OpenRouter API Key。")
        save(OPENROUTER, api_key)
    if LOOKUP in missing:
        # Existing lookup hashes must keep the same key across releases.
        save(LOOKUP, secrets.token_hex(32))
    for key, size in GENERATED_KEYS.items():
        if key in missing:
            save(key, secrets.token_urlsafe(size))
    if missing_versions():
        raise SetupError("尚有未建立的密鑰版本，請稍後重跑。")


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SetupError("請在自己的 Cloud Shell 互動終端機執行。")
    if gcloud("projects", "describe", PROJECT, "--format=value(projectNumber)") != NUMBER:
        raise SetupError("Google Cloud 專案編號不符。")
    print("只設定 drapo-prod-12345 的 IAM、OIDC、儲存、映像倉庫及密鑰。保留現有預算。")
    print("如未有連線資料，會建立同名 Neon Free 新加坡 PostgreSQL，並保存至 Google Secret Manager。")
    print("啟用 Vertex AI。日後 Worker 判讀新遊戲選單時會傳送裁剪過的標籤到全球端點，可能收費。")
    print("Worker 使用 Jev 時會經 OpenRouter 傳送遮蓋角色名牌的遊戲畫面，按 API 用量收費。")
    print("授權指定擁有人更新 main 後由 GitHub 自動部署。設定本身不部署、不開手機或搬移原機資料。", flush=True)
    script = BOOTSTRAP if BOOTSTRAP else Path(__file__).with_name("bootstrap.sh").read_text()
    subprocess.run(["bash", "-c", script, "bootstrap.sh", "setup"], check=True)
    provision()
    print("設定完成。資料庫密碼已由 Neon 產生。初次登入帳戶 admin 的密碼在 Secret Manager 的 drapo-initial-admin。")
    print("保留目前的 GCP_WIF_PROVIDER。擁有人更新 main 後，GitHub 會測試、核對計劃及自動部署。")


if __name__ == "__main__":
    try:
        main()
    except SetupError as error:
        sys.exit(str(error))
    except (EOFError, KeyboardInterrupt):
        sys.exit("設定已取消。")
    except (OSError, subprocess.SubprocessError, ValueError, IndexError, KeyError, TypeError, AttributeError):
        sys.exit("設定未完成。請檢查服務狀態和權限再重跑。沒有輸出私人資料。")
