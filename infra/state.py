"""Distinguish a clean first deployment from a lost Terraform state."""
import json
import os
from urllib.request import Request, urlopen


ENDPOINT = "https://storage.googleapis.com/storage/v1/b/drapo-prod-12345-terraform/o"
STATE = "prod/default.tfstate"


def check_state(token, fetch=urlopen):
    if not token:
        raise ValueError("Missing CI access token")
    # Check live objects, then include previous versions. Never treat an HTTP
    # error, missing permission, old version, or orphan lock as a clean project.
    for versions in ("false", "true"):
        url = ENDPOINT + "?prefix=prod%2F&maxResults=2&versions=" + versions
        request = Request(url, headers={"Authorization": "Bearer " + token})
        with fetch(request, timeout=20) as response:
            result = json.load(response)
        if result.get("kind") != "storage#objects":
            raise ValueError("Unexpected Cloud Storage response")
        objects = result.get("items", [])
        if versions == "false" and any(obj["name"] == STATE for obj in objects):
            return "existing"
        if objects or result.get("nextPageToken"):
            raise ValueError("找不到現行 Terraform state，請檢查 GCS 版本和鎖定記錄。")
    return "new"


if __name__ == "__main__":
    print(check_state(os.environ["STATE_TOKEN"]))
