"""Owner-only VMOS configuration. The CLI creates the first secret version only."""
import argparse
import json
import os
from pathlib import Path
import stat
import subprocess

from portal.master_provider import source_fingerprint
from portal.vmos import device_key, require
from scripts.vmos_handoff import Handoff, receipt
from scripts.vmos_preflight import load_keys
from scripts.vmos_trial import MASTER

PROJECT = "drapo-prod-12345"
NAME = "drapo-vmos-credentials"
WORKER = f"serviceAccount:drapo-worker@{PROJECT}.iam.gserviceaccount.com"


def _master_receipt(proof):
    """Read the original backup receipt, never a child's clone batch."""
    directory = proof.lstat()
    require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.getuid()
            and not directory.st_mode & 0o022)

    def value(name):
        with os.fdopen(os.open(proof / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)) as stream:
            info = os.fstat(stream.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                    and not info.st_mode & 0o022 and 0 < info.st_size <= 512)
            text = stream.read().strip()
            require(text and not any(c.isspace() for c in text))
            return text

    return value("v08pad"), value("v08finalbatch")


def with_master_source(config, proof):
    """Return a verified copy for the owner. No writes, secret rotation or repinning."""
    require(not os.getenv("DRAPO_COMPONENT") and not os.getenv("GITHUB_ACTIONS"))
    pad, batch = _master_receipt(proof)
    client = Handoff(config["access"], config["secret"])
    require(client.verify_backup(MASTER) == config["backup"])
    task = client.post("queryBackupBatch", batchId=batch)
    require(isinstance(task, dict) and task.get("batchId") == batch
            and all(type(task.get(field)) is int and task[field] == expected
                    for field, expected in (("taskStatus", 2), ("deviceCount", 1),
                                            ("successCount", 1), ("failCount", 0))))
    items = task.get("items")
    require(isinstance(items, list) and len(items) == 1)
    item = items[0]
    require(isinstance(item, dict) and item.get("status") == 2
            and item.get("padCode") == pad and item.get("backupId") == config["backup"])
    rows = client.post("userPadList")
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows))
    matches = [r for r in rows if r.get("padCode") == pad]
    require(len(matches) == 1)
    row = matches[0]
    require(row.get("countryCode") == "HK" and row.get("androidVersion") == "13"
            and row.get("configId") == 4 and row.get("configName") == "V08"
            and sum(str(r.get("equipmentId")) == str(row.get("equipmentId")) for r in rows) == 1
            and all(k not in item or str(item[k]) == str(row.get(k)) for k in ("userId", "equipmentId"))
            and isinstance(config["imports"], list) and device_key(row) not in config["imports"])
    pin = source_fingerprint(row)
    require(config.get("masterSource", pin) == pin)
    return dict(config, masterSource=pin)


def payload(keyfile, existing=None, proof=None):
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
    config = dict(access=access, secret=secret, backup=backup, imports=imports)
    if proof is not None:
        config = with_master_source(config, proof)
    return json.dumps(config).encode()


def cloud(*args, data=None):
    result = subprocess.run(["gcloud", "--project", PROJECT, "--quiet", *args],
                            input=data, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError("Secret Manager operation failed")
    return result.stdout.strip()


def install(keyfile, existing=None, proof=None):
    require(not os.getenv("DRAPO_COMPONENT") and not os.getenv("GITHUB_ACTIONS"))
    require(cloud("projects", "describe", PROJECT, "--format=value(projectNumber)") == b"481892049079")
    body = payload(keyfile, existing, proof)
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
    parser.add_argument("--proof", type=Path, help="Original master receipt directory with v08pad and v08finalbatch")
    args = parser.parse_args()
    try:
        install(args.key_file, args.reconcile, args.proof)
    except Exception:
        raise SystemExit("VMOS provisioning stopped. Check the pinned backup, receipt, IAM and versions.") from None
