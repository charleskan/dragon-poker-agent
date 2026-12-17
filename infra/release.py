"""Resolve public release metadata. No access to secret payloads, tags cannot be changed."""
import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import unquote
from urllib.request import HTTPRedirectHandler, Request, build_opener

PROJECT = "drapo-prod-12345"
NUMBER = "481892049079"
PACKAGE = "locations/asia-northeast1/repositories/drapo/packages/app"
SECRET_NAMES = {"db_version": "drapo-database-url", "clousd_version": "drapo-clousd-api-key",
                "vmos_version": "drapo-vmos-credentials",
                "django_version": "drapo-django-secret", "admin_version": "drapo-initial-admin"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Redirect blocked")


def get(url, token):
    if not token:
        raise ValueError("Empty credential")
    request = Request(url, headers={"Authorization": "Bearer " + token})
    with build_opener(NoRedirect).open(request, timeout=20) as result:
        return json.load(result)


def digest(sha, token, fetch=get):
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("Expected a Git commit")
    path = f"projects/{PROJECT}/{PACKAGE}"
    tag = fetch(f"https://artifactregistry.googleapis.com/v1/{path}/tags/{sha}", token)
    name = unquote(tag["name"])
    parent = name.rsplit("/tags/", 1)[0]
    version = unquote(tag["version"])
    if (parent not in [f"projects/{p}/{PACKAGE}" for p in (PROJECT, NUMBER)] or
            name != parent + "/tags/" + sha or not version.startswith(parent + "/versions/")):
        raise ValueError("Unexpected image")
    result = version.removeprefix(parent + "/versions/")
    if not re.fullmatch("sha256:[0-9a-f]{64}", result):
        raise ValueError("Bad digest")
    return result


def secret_version(secret, token, fetch, selector="latest"):
    path = f"secrets/{secret}/versions/"
    info = fetch(f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}/{path}{selector}", token)
    prefix, version = info["name"].rsplit("/", 1)
    if (prefix + "/" not in [f"projects/{p}/{path}" for p in (PROJECT, NUMBER)]
            or not re.fullmatch("[1-9][0-9]*", version) or info["state"] != "ENABLED"
            or selector not in ("latest", version)):
        raise ValueError("Secret version disabled or missing")
    return int(version)


def release(sha, token, fetch=get, *, jev_versions=""):
    if jev_versions and not re.fullmatch("[1-9][0-9]*,[1-9][0-9]*", jev_versions):
        raise ValueError("Expected two pinned Jev secret versions")
    data = {"digest": digest(sha, token, fetch)}
    for key, secret in SECRET_NAMES.items():
        data[key] = secret_version(secret, token, fetch)
    if jev_versions:
        tenant, key = jev_versions.split(",")
        data["jev_versions"] = {
            "tenant": secret_version("drapo-jev-tenant", token, fetch, tenant),
            "key": secret_version("drapo-openrouter-key", token, fetch, key),
        }
    return data


def main():
    if os.environ["PROJECT_NUMBER"] != NUMBER:
        raise ValueError("Unexpected project")
    sha, token = os.environ["GITHUB_SHA"], os.environ["STATE_TOKEN"]
    if sys.argv[1:] == ["published"]:
        try:
            digest(sha, token)
        except HTTPError as exc:
            if exc.code != 404:
                raise
            print("no")
        else:
            print("yes")
    elif not sys.argv[1:]:
        data = release(sha, token, jev_versions=os.getenv("DRAPO_JEV_VERSIONS", ""))
        print(json.dumps(data, sort_keys=True))
    else:
        raise ValueError("Invalid release operation")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, TypeError, URLError, TimeoutError, OSError):
        sys.exit("未能核對映像或密鑰版本。請確認已完成 Cloud Shell 設定，並重新預覽。")
