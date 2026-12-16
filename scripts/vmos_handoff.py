"""Reconcile a single existing daily rental when the original Mac is unavailable.

The receipt binds an exact HK payment second to a unique, non-shared V08 and
its one-day lease. It is not a substitute for order/clone records for any
provisioning or transfer operation. Only the post-transfer flow can use it.
"""
import argparse
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from zoneinfo import ZoneInfo

from portal.vmos import InventoryError
from scripts.vmos_preflight import load_keys
from scripts.vmos_resume import Existing
from scripts.vmos_trial import STATE, require


ZONE = ZoneInfo("Asia/Hong_Kong")
FORMAT = "%Y-%m-%d %H:%M:%S"
RECEIPT = "handoff.json"
ORIGINAL = ("order.ref", "order.lock", "clone.batch", "submission.lock")


def receipt(state):
    require(not any((state / name).exists() for name in ORIGINAL))
    path = state / RECEIPT
    props = path.lstat()
    require(stat.S_ISREG(props.st_mode) and props.st_size < 512
            and props.st_uid == os.getuid() and props.st_mode & 0o077 == 0)
    record = json.loads(path.read_bytes())
    require(set(record) == {"paid_at", "binding"} and len(record["binding"]) == 64)
    return record


class Handoff(Existing):
    def reconcile(self, paid_at):
        instant = datetime.strptime(paid_at, FORMAT).replace(tzinfo=ZONE)
        require(instant.strftime(FORMAT) == paid_at)
        epoch = int(instant.timestamp())
        devices = self.post("userPadList")
        candidates = [d for d in devices if d.get("createTime", 0) // 1000 == epoch
                      and d.get("signExpirationTime", 0) // 1000 == epoch + 86400]
        require(len(candidates) == 1)
        device = candidates[0]
        require(device["equipmentId"] and device["padCode"] and device["userId"])
        self.pad = device["padCode"]
        self.equipment = str(device["equipmentId"])
        self.prior = {d["padCode"] for d in devices if d is not device}
        self.expires = device["signExpirationTime"] / 1000
        self.validate(device)
        filters = dict(type=2, tradeType=1, completeStartTime=paid_at, completeEndTime=paid_at,
                       page=1, rows=5)
        payments = self._request("selectPaidOrderList", "POST", json.dumps(filters, separators=(",", ":")))
        require(payments["total"] == 1 and len(payments["records"]) == 1)
        bill = payments["records"][0]
        require(bill["type"] == 2 and bill["status"] == 1 and bill["amount"] == -100
                and bill["orderId"] and bill["completeTime"] == paid_at)
        values = [device["userId"], self.pad, self.equipment, device["createTime"],
                  device["signExpirationTime"], bill["orderId"]]
        return dict(paid_at=paid_at, binding=sha256(json.dumps(values).encode()).hexdigest())

    def validate(self, device):
        super().validate(device)
        require(device["isTrialEquipment"] is False and device["shareStatus"] == "not_sharing"
                and device["status"] == 1 and device["signExpirationTime"] / 1000 == self.expires)

    def resolve(self, *, after_transfer=False):
        require(after_transfer and not (STATE / "grass.lock").exists())
        record = receipt(STATE)
        require(self.reconcile(record["paid_at"]) == record)
        self.ready()
        return self

    def provision(self, report):
        raise InventoryError("A handoff cannot start a new transfer")


def pin(paid_at):
    folder = Path("private/vmos-e2e")
    require(not os.environ.get("DRAPO_COMPONENT") and not folder.is_symlink())
    require(not any((folder / name).exists() for name in (*ORIGINAL, "grass.lock", "download.lock")))
    keys = Path.home() / ".config/dragon-poker-agent/vmos.env"
    device = Handoff(*load_keys(keys))
    record = device.reconcile(paid_at)
    device.ready()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (folder / RECEIPT).exists():
        require(record == receipt(folder))
    else:
        with (folder / RECEIPT).open("x") as f:
            json.dump(record, f)
    print("已唯讀核對一部香港 V08 及唯一日租付款。到期時間",
          datetime.fromtimestamp(device.expires, ZONE).strftime(FORMAT), "HKT")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--paid-at", required=True, help="Exact Hong Kong time, YYYY-MM-DD HH:MM:SS")
    os.umask(0o077)
    try:
        pin(parser.parse_args().paid_at)
    except (InventoryError, ValueError, KeyError, OSError, TypeError):
        raise SystemExit("未能核對日租機與交易資料。沒有操作手機。") from None
