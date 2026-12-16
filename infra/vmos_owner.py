"""Owner-only initial provisioning. Run from the repository with python -m infra.vmos_owner."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from portal.vmos import device_key, require
from scripts.vmos_handoff import Handoff, receipt
from scripts.vmos_preflight import load_keys
from scripts.vmos_trial import MASTER

PROJECT = "drapo-prod-12345"
NAME = "drapo-vmos-credentials"
WORKER = f"serviceAccount:drapo-worker@{PROJECT}.iam.gserviceaccount.com"


def payload(keyfile, existing=None):
    access, secret = load_keys(keyfile)
    client = Handoff(access, secret)
    backup = client.verify_backup(MASTER)
    imports = []
    if existing:
        # Only the previously reconciled rental. Never enumerate unclaimed phones in the UI.
        record = receipt(existing)
        require(client.reconcile(record["paid_at"]) == record)
        child, = [r for r in client.post("userPadList") if r["padCode"] == client.pad]
        client.validate(child)
        imports.append(device_key(child))
    return json.dumps(dict(access=access, secret=secret, backup=backup, imports=imports)).encode()


def cloud(*args, data=None):
    result = subprocess.run(["gcloud", "--project", PROJECT, "--quiet", *args],
                            input=data, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError("Secret Manager operation failed")
    return result.stdout.strip()


def install(keyfile, existing=None):
    require(not os.getenv("DRAPO_COMPONENT") and not os.getenv("GITHUB_ACTIONS"))
    require(cloud("projects", "describe", PROJECT, "--format=value(projectNumber)") == b"481892049079")
    body = payload(keyfile, existing)
    names = cloud("secrets", "list", "--format=value(name)").decode().splitlines()
    if NAME not in {name.split("/")[-1] for name in names}:
        cloud("secrets", "create", NAME, "--replication-policy=automatic")
    require(not cloud("secrets", "versions", "list", NAME, "--format=value(name)"))
    cloud("secrets", "versions", "add", NAME, "--data-file=-", "--format=none", data=body)
    cloud("secrets", "add-iam-policy-binding", NAME, "--role=roles/secretmanager.secretAccessor",
          "--member=" + WORKER, "--format=none")
    print("VMOS credential version created for the Drapo worker.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--key-file", type=Path, required=True)
    parser.add_argument("--reconcile", type=Path, help="Private directory containing a reconciled handoff receipt")
    args = parser.parse_args()
    try:
        install(args.key_file, args.reconcile)
    except Exception:
        raise SystemExit("VMOS provisioning stopped. Check the pinned backup, receipt, IAM and versions.") from None
