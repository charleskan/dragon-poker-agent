"""Operator-only local registration. Never pair, connect a network address or open the game."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import tempfile

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "portal.settings")

from django.conf import settings

from drapo.adb_runtime import Android
from portal.providers import LocalDevice, local_devices, valid_serial


def register(serial, label):
    if not valid_serial(serial):
        raise ValueError("Only an already authorized local ADB serial is supported")
    if not label.strip() or len(label) > 128 or not label.isprintable():
        raise ValueError("Invalid label")
    phone = Android(serial, None)
    android_id = phone.cmd("shell", "settings", "get", "secure", "android_id").decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{16}", android_id):
        raise ValueError("Missing device identifier")
    phone.android_id = android_id
    phone.ready()
    entry = LocalDevice(serial, label, android_id)
    state = settings.STATE
    with (state / "devices.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rows = local_devices()
        if entry in rows:
            return
        if any(d.name == entry.name or d.label == label or d.serial == serial for d in rows):
            raise ValueError("Duplicate registration")
        config = {"adb": [vars(d) for d in [*rows, entry]]}
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            data = Path(tmp) / "devices.json"
            data.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n")
            data.chmod(0o600)
            data.replace(state / "devices.json")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Register an existing dedicated Android handset")
    parser.add_argument("serial")
    parser.add_argument("label")
    opts = parser.parse_args()
    try:
        register(opts.serial, opts.label)
    except Exception:
        raise SystemExit("未能登記。請核對 ADB 授權、裝置識別、畫面比例、遊戲安裝與重複標籤。") from None
    print("已核對自管裝置。可在「租戶管理」選擇此裝置。")
