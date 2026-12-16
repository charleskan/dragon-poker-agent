"""Reattach the same purchased child. No order or clone operation."""
from scripts.vmos_trial import ORDER, STATE, Trial, require
from scripts.vmos_preflight import load_keys
from pathlib import Path


class Existing(Trial):
    def post(self, name, **body):
        require(name in ("userPadList","queryBackupBatch","padDetails","openOnlineAdb","adb"))
        return super().post(name, **body)

    def resolve(self):
        require((STATE/"order.lock").read_text().strip() == ORDER)
        data = self.lookup()
        order, = data["orders"]
        equipment, = data["equipmentList"]
        require(order["payPrice"] == 100 and order["goodNum"] == 1 and order["orderStatus"] == 1)
        self.equipment = str(equipment["equipmentId"])
        child, = [x for x in self.post("userPadList") if str(x["equipmentId"])==self.equipment]
        self.pad = child["padCode"]
        self.prior = {(STATE/"v08pad").read_text().strip()}
        self.validate(child)
        require(self.pad and (not equipment.get("padCode") or equipment["padCode"]==self.pad))
        batch = self.post("queryBackupBatch",batchId=(STATE/"clone.batch").read_text().strip())
        item, = batch["items"]
        require(batch["taskStatus"]==2 and batch["successCount"]==1 and
                item["padCode"]==self.pad and item["status"]==2)
        self.ready()
        return self

    def provision(self, report):
        self.resolve()
        report("已核對原訂單和還原批次，沿用同一部 V08。")


def existing():
    return Existing(*load_keys(Path("/run/vmos.env")))
