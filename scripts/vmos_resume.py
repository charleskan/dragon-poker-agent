"""Reattach the same purchased child. No order or clone operation."""
import re
from scripts.vmos_trial import ORDER, STATE, Trial, local_keys, require


def check_records(state, *, after_transfer):
    """Check the original records without modifying or recreating any of them."""
    def value(name):
        path = state / name
        require(path.is_file() and not path.is_symlink() and path.stat().st_size <= 4096)
        result = path.read_text().strip()
        require(result)
        return result

    order = value("order.ref")
    require(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", order) and value("order.lock") == order)
    master = value("v08pad")
    batch = value("clone.batch")
    submitted = state / "submission.lock"
    require(not submitted.is_symlink() and submitted.is_file() == after_transfer)
    require(not (state / "grass.lock").exists())
    if not after_transfer:
        require(not (state / "download.lock").exists())
    return order, master, batch


class Existing(Trial):
    def post(self, name, **body):
        require(name in ("userPadList","queryBackupBatch","padDetails","openOnlineAdb","adb"))
        return super().post(name, **body)

    def resolve(self, *, after_transfer=False):
        reference, master, batch_id = check_records(STATE, after_transfer=after_transfer)
        require(reference == ORDER)
        data = self.lookup()
        order, = data["orders"]
        equipment, = data["equipmentList"]
        require(order["payPrice"] == 100 and order["goodNum"] == 1 and order["orderStatus"] == 1)
        self.equipment = str(equipment["equipmentId"])
        require(self.equipment not in ("", "None"))
        child, = [x for x in self.post("userPadList") if str(x["equipmentId"])==self.equipment]
        self.pad = child["padCode"]
        self.prior = {master}
        self.validate(child)
        require(self.pad and (not equipment.get("padCode") or equipment["padCode"]==self.pad))
        batch = self.post("queryBackupBatch",batchId=batch_id)
        item, = batch["items"]
        require(batch["taskStatus"]==2 and batch["successCount"]==1 and
                item["padCode"]==self.pad and item["status"]==2)
        self.expires = child["signExpirationTime"] / 1000
        self.ready()
        return self

    def provision(self, report):
        self.resolve()
        report("已核對原訂單和還原批次，沿用同一部 V08。")


def existing(*, after_transfer=False):
    if (STATE / "handoff.json").exists():
        require(after_transfer)
        from scripts.vmos_handoff import Handoff
        return Handoff(*local_keys())
    return Existing(*local_keys())
