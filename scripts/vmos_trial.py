"""Single local E2E order. Never included in Dockerfile.cloud."""
from datetime import datetime
import json
import os
import re
from pathlib import Path
import shutil
import time
from zoneinfo import ZoneInfo

from portal.vmos import Inventory, InventoryError
from scripts.vmos_preflight import load_keys

STATE = Path("/trial")
ORDER_FILE = STATE / "order.ref"
ORDER = ORDER_FILE.read_text().strip() if ORDER_FILE.is_file() else ""


def require(value):
    if not value:
        raise InventoryError("Unexpected trial state")


class Trial(Inventory):
    def post(self, name, **body):
        require(name in {"userPadList", "queryBackupBatch", "createMoneyOrder",
                         "clonePadBackup", "padDetails", "openOnlineAdb", "adb"})
        return self._request(name, "POST", json.dumps(body, separators=(",", ":")))

    def lookup(self):
        return self._request("getOrderByCustomOrderNo","GET","customOrderNo="+ORDER)

    def master_backup(self, pad, batch):
        """The original pad and batch, never the newest label, identify the seed."""
        require(pad and batch)
        task = self.post("queryBackupBatch", batchId=batch)
        require(isinstance(task, dict) and task.get("batchId") == batch
                and all(type(task.get(field)) is int and task[field] == expected
                        for field, expected in (("taskStatus", 2), ("deviceCount", 1),
                                                ("successCount", 1), ("failCount", 0))))
        items = task.get("items")
        require(isinstance(items, list) and len(items) == 1)
        item = items[0]
        require(isinstance(item, dict) and type(item.get("status")) is int and item["status"] == 2
                and item.get("padCode") == pad and item.get("backupId"))
        require(self.verify_backup(backup_id=item["backupId"]) == item["backupId"])
        return item

    def check(self):
        require(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", ORDER))
        require(not (STATE/"order.lock").exists())
        master = (STATE/"v08pad").read_text().strip()
        batch = (STATE/"v08finalbatch").read_text().strip()
        backup = self.master_backup(master, batch)["backupId"]
        devices = self.post("userPadList")
        self.prior = {d["padCode"] for d in devices}
        self.existing = {str(d["equipmentId"]) for d in devices}
        require(master in self.prior)
        offer = self.day_offer()
        require(offer.sku == 13 and offer.price_cents == 100 and offer.in_stock
                and offer.shortfall_cents == 0)
        return backup

    def buy(self, report):
        with (STATE/"order.lock").open("x") as f:
            f.write(ORDER)
        report("已核對備份、庫存與價錢，正在租一部香港 V08。")
        try:
            result = self.post("createMoneyOrder", customOrderNo=ORDER, goodId=13,
                               goodNum=1, androidVersionName="Android13", countryCode="HK",
                               autoRenew=False)
        except InventoryError:
            result = None
        for _ in range(12):
            if result and result.get("equipmentList") and result.get("orders"):
                break
            time.sleep(5)
            result = self.lookup()
        equipment, = result["equipmentList"]
        order, = result["orders"]
        require(order["payPrice"] == 100 and order["goodNum"] == 1 and order["orderStatus"] == 1)
        self.equipment = str(equipment["equipmentId"])
        require(self.equipment not in self.existing and self.equipment not in ("", "None"))
        for _ in range(24):
            devices = [d for d in self.post("userPadList") if str(d["equipmentId"]) == self.equipment]
            if devices:
                break
            time.sleep(5)
        child, = devices
        self.pad = child["padCode"]
        require(self.pad and self.pad not in self.prior and
                (not equipment.get("padCode") or self.pad == equipment["padCode"]))
        self.validate(child)
        self.expires = child["signExpirationTime"] / 1000
        until = datetime.fromtimestamp(child["signExpirationTime"]/1000, ZoneInfo("Asia/Hong_Kong"))
        report(f"新機已核對，US$1，不續租。香港時間 {until:%m/%d %H:%M} 到期。")

    def validate(self, device):
        require(self.pad not in self.prior and device["padCode"] == self.pad and
                str(device["equipmentId"]) == self.equipment and device["configName"] == "V08" and
                device["configId"] == 4 and device["androidVersion"] == "13" and
                device["countryCode"] == "HK" and device["monthTransferSwitch"] is False and
                0 < device["signExpirationTime"]/1000-time.time() <= 86520)

    def ready(self):
        for _ in range(36):
            info, = self.post("padDetails", padCodes=[self.pad], page=1, rows=10)["pageData"]
            require(info["padCode"] == self.pad)
            if info.get("padStatus") == 10 and info.get("online") == 1:
                child, = [d for d in self.post("userPadList") if d["padCode"] == self.pad]
                self.validate(child)
                require(child["status"] == 1)
                return
            time.sleep(5)
        raise TimeoutError

    def provision(self, report):
        backup = self.check()
        self.buy(report)
        self.ready()
        require(self.verify_backup(backup_id=backup) == backup)
        report("正在將已核對的母機備份還原至新機。")
        batch = self.post("clonePadBackup", vcPadBackupList=[{"backupId":backup}],
                          pads=[{"padCode":self.pad}])
        batch_id = str(batch["batchId"])
        (STATE/"clone.batch").write_text(batch_id)
        for _ in range(48):
            time.sleep(9)
            q = self.post("queryBackupBatch", batchId=batch_id)
            if q.get("taskStatus") == 2:
                item, = q["items"]
                require(item["padCode"] == self.pad and item["status"] == 2 and
                        q.get("successCount") == 1)
                break
            require(not q.get("failCount"))
        else:
            raise TimeoutError
        report("還原成功，等候 Android 重新上線。")
        time.sleep(30)
        self.ready()


def local_keys():
    # A single Docker Desktop file bind can be owned by root. A read-only
    # bind of the dedicated credential directory preserves the child's uid.
    path = Path("/run/drapo-auth/vmos.env")
    return load_keys(path if path.is_file() else Path("/run/vmos.env"))


def client():
    if os.getenv("DRAPO_VM_RESUME")=="1":
        from scripts.vmos_resume import existing
        return existing()
    return Trial(*local_keys())


def preflight(*, after_transfer=False):
    from scripts.vmos_android import connect
    from scripts.vmos_game import transfer_and_play
    from drapo.stamina import reader_available
    from scripts.vmos_clipboard import SERVER, DIGEST, sha256
    require(reader_available() and all(shutil.which(name) for name in ("adb","ssh","tesseract")))
    from scripts.vmos_after import SAMPLE, reference
    if after_transfer or SAMPLE.is_file():
        from scripts.vmos_profile import Grass
        reference(SAMPLE)
        Grass(STATE)
    require(not any((STATE / name).exists() for name in ("grass.lock", "grass.complete")))
    if after_transfer:
        from scripts.vmos_resume import existing
        require(os.getenv("DRAPO_VM_RESUME") == "1")
        existing(after_transfer=True).resolve(after_transfer=True)
        return
    require(not any((STATE/name).exists() for name in ("handoff.json", "submission.lock", "download.lock"))
            and sha256(SERVER.read_bytes()).hexdigest()==DIGEST)
    if os.getenv("DRAPO_VM_RESUME")=="1":
        client().resolve()
    else:
        client().check()


def execute(offer):
    from scripts.vmos_android import connect
    if offer.after_transfer:
        from scripts.vmos_game import after_transfer
        from scripts.vmos_resume import existing
        require(os.getenv("DRAPO_VM_RESUME") == "1")
        trial = existing(after_transfer=True).resolve(after_transfer=True)
        offer.report("已核對 V08 原機及租期，不再租機或引繼。")
        with connect(trial, offer.report, preserve_geometry=True) as phone:
            result = after_transfer(phone, offer.report, trial.expires)
        offer.report(result)
        return
    from scripts.vmos_game import transfer_and_play
    trial = client()
    trial.provision(offer.report)
    with connect(trial, offer.report) as phone:
        result = transfer_and_play(phone, offer, trial.expires)
    offer.report(result)
