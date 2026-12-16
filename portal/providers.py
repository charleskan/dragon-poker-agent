"""Provider boundary. Only the operator can register a local Android transport."""

import asyncio
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re

from django.conf import settings
from django.utils.crypto import salted_hmac

from drapo.adb_runtime import Android
from drapo.device import api_key, Clousd
from drapo.policy import warm_policy
from drapo.quests import select_route
from drapo.route import known_route
from drapo.stream import run_live
from scripts.farm import session
from scripts.play_session import verify_phone
from .provision import FirstBoot
from .vmos_runtime import VMOS


@dataclass(frozen=True)
class LocalDevice:
    serial: str
    label: str
    android_id: str

    @property
    def name(self):
        return "adb-" + sha256(self.android_id.encode()).hexdigest()[:32]

    @property
    def token(self):
        return salted_hmac("drapo.adb", self.name + "\0" + self.label, algorithm="sha256").hexdigest()


def valid_serial(serial):
    if not isinstance(serial, str):
        return False
    if re.fullmatch(r"127\.0\.0\.1:\d{1,5}", serial):
        return 1 <= int(serial.split(":")[1]) <= 65535
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", serial))


def local_devices():
    config = settings.STATE / "devices.json"
    if not config.exists():
        return []
    if (
        config.is_symlink()
        or config.stat().st_uid != os.getuid()
        or config.stat().st_mode & 0o077
        or config.stat().st_size > 16384
    ):
        raise ValueError("Check devices.json permissions")
    data = json.loads(config.read_text())
    if type(data) != dict or set(data) != {"adb"} or type(data["adb"]) != list:
        raise ValueError("Invalid transport catalogue")
    result = []
    for record in data["adb"]:
        if type(record) != dict or set(record) != {"serial", "label", "android_id"}:
            raise ValueError("Invalid device")
        item = LocalDevice(**record)
        if (
            not all(type(v) == str for v in record.values())
            or not valid_serial(item.serial)
            or not re.fullmatch(r"[0-9a-f]{16}", item.android_id)
            or not item.label.strip()
            or len(item.label) > 128
            or not item.label.isprintable()
            or any(
                d.label == item.label or d.serial == item.serial or d.name == item.name for d in result
            )
        ):
            raise ValueError("Invalid or duplicate device")
        result.append(item)
    return result


class OnDemand:
    def __init__(self, t, runner):
        self.t = t
        self.runner = runner
        self.first_boot = None
        key = api_key()
        if t.cloud_setup in ("new", "locate"):
            self.first_boot = FirstBoot(t, runner, key)
        else:
            self.phone = Clousd(key, t.device)
            self.phone.power_notice = runner.power_update

    def refresh(self):
        stopped = verify_phone(self.phone, self.t.device, self.t.label)
        self.runner.set_device(
            "stopped" if stopped else "busy", self.phone.call("GET", "/balance")["balance"]
        )
        return "success", "已核對雲手機電源狀態，沒有開機"

    def run(self, args, stop):
        if self.first_boot:
            return self.first_boot.run(args)
        return session(self.phone, args, stop)


class Attached:
    def __init__(self, t, runner):
        self.runner = runner
        item = next((d for d in local_devices() if d.name == t.device and d.label == t.label), None)
        if not item:
            raise RuntimeError("Wrong device")
        self.phone = Android(item.serial, item.android_id)

    def refresh(self):
        self.phone.ready()
        self.runner.set_device("ready")
        return "success", "已核對自管 Android 裝置和遊戲安裝狀態"

    def run(self, args, stop):
        self.phone.ready()
        base = known_route(args.route, "local")
        args.calibrated = select_route(base, args.quest, entry=args.quest_entry)
        if args.identity:
            args.identity.replace_names(args.calibrated)
        args.manage = args.network_check = False
        inspect = getattr(args, "inspect_account", None)
        if not inspect:
            warm_policy(args.team)
            warm_policy("cpu")
        if stop.is_set():
            return 0
        self.runner.set_device("attached")
        self.runner.update("已連接自管 Android 裝置", phase="login")
        try:
            return asyncio.run((inspect or run_live)(self.phone, args, stop))
        finally:
            self.runner.set_device("ready")
            self.runner.update("已釋放 ADB 連線，自管裝置仍在運作", phase="off")


PROVIDERS = {"clousd": OnDemand, "vmos": VMOS, "adb": Attached}
