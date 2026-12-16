"""VMOSCloud worker. One durable order and restore intent per explicit reservation."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import time
from zoneinfo import ZoneInfo

from django.db import transaction

from drapo.device import PACKAGE
from drapo.policy import warm_policy
from drapo.registration import Unrecognized
from drapo.stream import run_live
from .accounts import allowed, audit
from .models import Job, Tenant
from .provision import ACCESS, SetupError
from .vmos import Inventory, InventoryError, device_key, require

MASTER = "Drapo-V08-Master-20261216-NoNotify"
PRICE = 100
SKU = 13
UNSURE = "未能核對 VMOS 原訂單。請稍後重試，只會查詢同一筆訂單。"
RESTORE = "VMOS 還原結果未明，請在 VMOSCloud 核對原批次。系統不會再次覆寫手機。"
FAILED = "未能核對 VMOS 租期、裝置或連線，已停止。請在 VMOSCloud 核對原機及 ADB 狀態。"


def fingerprint(value):
    require(value)
    return hashlib.sha256(str(value).encode()).hexdigest()


def daily(row):
    now = time.time() * 1000
    return (row.get("countryCode") == "HK" and row.get("androidVersion") == "13"
            and row.get("configId") == 4 and row.get("configName") == "V08"
            and row.get("isTrialEquipment") is False and row.get("monthTransferSwitch") is False
            and row.get("shareStatus") == "not_sharing" and row.get("authorizeStatus") == "unauthorized"
            and type(row.get("createTime")) is int and type(row.get("signExpirationTime")) is int
            and row["createTime"] <= now < row["signExpirationTime"]
            and abs(row["signExpirationTime"] - row["createTime"] - 86400000) < 2000)


def expiry(row):
    return datetime.fromtimestamp(row["signExpirationTime"] / 1000, timezone.utc).isoformat()


def unique(rows, child):
    require(child.get("padCode") and child.get("equipmentId") and daily(child))
    require(sum(r["padCode"] == child["padCode"] for r in rows) == 1)
    require(sum(str(r["equipmentId"]) == str(child["equipmentId"]) for r in rows) == 1)
    return child


class Client(Inventory):
    @classmethod
    def worker(cls):
        require(os.getenv("DRAPO_COMPONENT") == "worker")
        config = json.loads(os.environ["VMOS_CREDENTIALS"])
        client = cls(config["access"], config["secret"])
        client.backup = config["backup"]
        client.imports = set(config["imports"])
        require(isinstance(client.backup, str) and client.backup and
                all(re.fullmatch(r"vmos-[0-9a-f]{64}", k) for k in client.imports))
        return client

    def post(self, name, **data):
        require(name in ("userPadList", "padDetails", "queryBackupBatch", "createMoneyOrder",
                         "clonePadBackup", "openOnlineAdb", "adb"))
        return self._request(name, "POST", json.dumps(data, separators=(",", ":")))

    def lookup(self, order):
        require(re.fullmatch("dp[0-9a-f]{32}", order))
        return self._request("getOrderByCustomOrderNo", "GET", "customOrderNo=" + order)

    def offer(self):
        require(self.verify_backup(MASTER) == self.backup)
        day = self.day_offer()
        require(day.sku == SKU and day.price_cents == PRICE)
        return {"price": PRICE, "balance": day.balance_cents, "stock": day.in_stock,
                "available": day.in_stock and not day.shortfall_cents, "template": fingerprint(self.backup)}

    def catalogue(self):
        rows = self.post("userPadList")
        devices = []
        for item in rows:
            if daily(item) and device_key(item) in self.imports:
                unique(rows, item)
                until = datetime.fromisoformat(expiry(item)).astimezone(ZoneInfo("Asia/Hong_Kong"))
                devices.append(dict(key=device_key(item), expires=expiry(item),
                                    label=f"VMOS · 香港 V08 · {until:%m/%d %H:%M} 到期（香港）"))
        try:
            offer = self.offer()
        except (InventoryError, KeyError, TypeError, ValueError):
            # Lost backup permission or a changed quote must never strand an imported role.
            offer = None
        return dict(devices=devices, offer=offer)

    def resolve(self, key, lease):
        require(key and (key in self.imports if lease.get("imported") else
                         lease.get("order") and lease.get("assigned") == key))
        rows = self.post("userPadList")
        item, = [r for r in rows if daily(r) and device_key(r) == key]
        unique(rows, item)
        require(expiry(item) == lease["expires"])
        self.pad = item["padCode"]
        self.key = key
        self.expires = item["signExpirationTime"] / 1000
        return item

    def ready(self):
        for _ in range(36):
            if self.stop.is_set() or time.time() + 60 >= self.expires:
                raise SetupError("工作已停止或 VMOS 租期將結束，沒有繼續操作。")
            info, = self.post("padDetails", padCodes=[self.pad], page=1, rows=10)["pageData"]
            require(info["padCode"] == self.pad)
            if info.get("padStatus") == 10 and info.get("online") == 1:
                rows = self.post("userPadList")
                item, = [r for r in rows if r["padCode"] == self.pad]
                require(device_key(unique(rows, item)) == self.key and item["status"] == 1)
                return
            self.stop.wait(5)
        raise SetupError("VMOS 子機仍未上線，請稍後接續原機。")


def check_worker():
    """Owner-invoked release check. No dispatch/claim, orders, restores, shell or phone connections."""
    from pathlib import Path
    import shutil
    from scripts.vmos_clipboard import DIGEST
    from .models import Dispatch
    from .providers import PROVIDERS
    from .vmos_panels import BOXES, patterns
    from .vmos_visit import VmosVisit

    require(PROVIDERS["vmos"] is VMOS and VmosVisit and set(patterns()) == set(BOXES) | {"download"})
    require(shutil.which("adb") and shutil.which("ssh") and os.access("scripts/vmos_askpass", os.X_OK))
    require(hashlib.sha256(Path("/app/scrcpy-server").read_bytes()).hexdigest() == DIGEST)
    Dispatch.objects.filter(vmos_pending=True).exists()
    result = Client.worker().catalogue()
    require(result.get("offer") and result["offer"]["price"] == PRICE)
    choices = sum(t.can_switch_vmos and not t.jobs.filter(active=True).exists()
                  for t in Tenant.objects.filter(provider="clousd", enabled=True, signature=None))
    print("VMOS readiness OK", "worker, schema, backup, day offer, SSH, ADB, clipboard and UI labels verified.",
          "Eligible imports:", len(result["devices"]), "Switchable reservations:", choices, flush=True)


class Rental:
    def __init__(self, tenant, runner, client):
        self.t, self.runner, self.client = tenant, runner, client
        self.stop = client.stop = runner.stop
        self.just_restored = False

    @property
    def lease(self):
        return self.t.handover["vmos"]

    def update(self, *, record=False, device=None, event=None, **changes):
        """Lock tenant before job, recheck authority and commit before every irreversible operation.

        Recording a response after cancellation cannot trigger another remote operation.
        """
        from .imports import occupied

        with transaction.atomic():
            t = Tenant.objects.select_for_update().get(pk=self.t.pk)
            job = Job.objects.select_for_update(of=("self",)).select_related("actor").get(
                pk=self.runner.job_id, tenant=t)
            lease = t.handover.get("vmos")
            if (t.provider != "vmos" or t.device != self.t.device or t.revision != self.t.revision
                    or lease != self.lease or job.action != self.runner.action):
                raise SetupError(ACCESS)
            if not record and (self.stop.is_set() or not job.active or job.stop or not job.actor or
                               not job.actor.is_active or not allowed(job.actor, t) or
                               job.action == "link" and (not job.actor.is_superuser or
                               t.enrollee_id != job.actor_id or not t.vmos_setup)):
                raise SetupError(ACCESS)
            if not changes and not device:
                return
            for marker, permission in (("transfer_sent", "vmosTransfer"), ("download_sent", "vmosDownload")):
                if changes.get(marker) and (lease.get(marker) or not lease.get("restored")
                                            or job.options.get(permission) is not True):
                    raise SetupError(ACCESS)
            if job.action != "link" or not t.vmos_setup or lease.get("imported"):
                raise SetupError(ACCESS)
            if changes.get("submitted") and (job.options.get("rentVmos") is not True or
                                              t.vmos_setup != "new" or t.device):
                raise SetupError(ACCESS)
            if device:
                if t.device or device in occupied():
                    raise SetupError(ACCESS)
                t.device = device
                t.revision += 1
            t.handover["started"] = True
            lease.update(changes)
            t.save(update_fields=["device", "handover", "revision"])
            if event:
                audit(job.actor, event, t)
            self.t.device, self.t.revision, self.t.handover = t.device, t.revision, t.handover

    def buy(self):
        client = self.client
        offer = client.offer()
        if not offer["available"] or offer["template"] != self.lease["template"]:
            raise SetupError("VMOS 備份、庫存或餘額已改變，沒有下單。")
        order = self.lease["order"]
        require(re.fullmatch("dp[0-9a-f]{32}", order))
        rows = client.post("userPadList")
        prior = {k: [fingerprint(r[k]) for r in rows] for k in ("padCode", "equipmentId")}
        self.update(submitted=True, prior=prior, requested=int(time.time()),
                    event="確認租用一部香港 VMOS V08 · US$1 · 24 小時 · 不續租")
        self.runner.update("已核對報價及備份，正在租用一部香港 V08。", phase="rent")
        try:
            return client.post("createMoneyOrder", customOrderNo=order, goodId=SKU, goodNum=1,
                               androidVersionName="Android13", countryCode="HK", autoRenew=False)
        except InventoryError:
            return None

    def locate(self, result):
        for _ in range(12):
            if result and result.get("equipmentList") and result.get("orders"):
                break
            if self.stop.wait(5):
                raise SetupError(UNSURE)
            try:
                result = self.client.lookup(self.lease["order"])
            except InventoryError:
                result = None
        else:
            raise SetupError(UNSURE)
        order, = result["orders"]
        equipment, = result["equipmentList"]
        require(order["payPrice"] == PRICE and order["goodNum"] == 1 and order["orderStatus"] == 1)
        require(all(x.get("customOrderNo", self.lease["order"]) == self.lease["order"]
                    for x in (result, order)))
        prior = self.lease["prior"]
        eid = equipment["equipmentId"]
        require(fingerprint(eid) not in prior["equipmentId"])
        for _ in range(24):
            rows = self.client.post("userPadList")
            matches = [r for r in rows if str(r["equipmentId"]) == str(eid)]
            if matches:
                child, = matches
                unique(rows, child)
                require(fingerprint(child["padCode"]) not in prior["padCode"]
                        and child["createTime"] / 1000 >= self.lease["requested"] - 10
                        and (not equipment.get("padCode") or equipment["padCode"] == child["padCode"]))
                key = device_key(child)
                require(key not in self.client.imports)
                self.update(record=True, device=key, assigned=key, expires=expiry(child),
                            event="已核對並綁定 VMOS 日租子機")
                return
            if self.stop.wait(5):
                break
        raise SetupError(UNSURE)

    def restore(self):
        c = self.client
        if not self.lease.get("clone_sent"):
            c.ready()
            require(fingerprint(c.verify_backup(MASTER)) == self.lease["template"] == fingerprint(c.backup))
            require(self.t.device == self.lease["assigned"] and self.t.device not in c.imports)
            self.update(clone_sent=True, event="將已核對 VMOS 備份還原至本訂單子機")
            self.runner.update("正在還原已預裝 Dragon Poker 的 V08 備份。", phase="restore")
            batch = c.post("clonePadBackup", vcPadBackupList=[{"backupId": c.backup}],
                           pads=[{"padCode": c.pad}])
            require(batch.get("batchId"))
            self.update(record=True, batch=str(batch["batchId"]))
        if not self.lease.get("batch"):
            raise SetupError(RESTORE)
        for _ in range(48):
            if self.stop.wait(9):
                raise SetupError(RESTORE)
            reply = c.post("queryBackupBatch", batchId=self.lease["batch"])
            require(not reply.get("failCount"))
            if reply.get("taskStatus") == 2:
                item, = reply["items"]
                require(reply["successCount"] == 1 and item["status"] == 2 and item["padCode"] == c.pad)
                if item.get("backupId"):
                    require(fingerprint(item["backupId"]) == self.lease["template"])
                self.update(record=True, restored=True, event="VMOS 子機還原完成")
                self.just_restored = True
                self.runner.update("已核對還原結果，等候 Android 上線。", phase="restore")
                self.stop.wait(30)
                return
        raise SetupError("還原仍在進行，請稍後查詢同一批次。")

    def prepare(self):
        self.just_restored = False
        self.update()
        if self.t.vmos_setup == "uncertain":
            raise SetupError(RESTORE)
        if not self.t.device:
            require(self.t.vmos_setup in ("new", "locate") and self.runner.action == "link")
            result = self.buy() if self.t.vmos_setup == "new" else None
            self.locate(result)
        self.update()
        self.client.resolve(self.t.device, self.lease)
        if not self.lease.get("imported") and not self.lease.get("restored"):
            require(self.t.vmos_setup and self.runner.action == "link")
            self.restore()
        self.update()


class VMOS:
    def __init__(self, tenant, runner):
        self.t, self.runner = tenant, runner

    def refresh(self):
        try:
            c = Client.worker()
            item = c.resolve(self.t.device, self.t.handover["vmos"])
        except (InventoryError, ValueError, KeyError, TypeError):
            self.runner.set_device("unknown")
            return "incomplete", "未能核對 VMOS 原機及租期，沒有開啟 ADB。"
        self.runner.set_device("leased" if item.get("status") == 1 else "unknown")
        return "success", "已核對 VMOS 日租機和租期，未開啟 ADB。"

    def run(self, args, stop):
        from scripts.vmos_android import connect

        runner = self.runner
        try:
            c = Client.worker()
            rental = Rental(self.t, runner, c)
            rental.prepare()
            remaining = int(c.expires - time.time()) - 90
            if remaining < 120:
                raise SetupError("VMOS 日租即將到期，沒有開啟 ADB 或續租。")
            inspect = getattr(args, "inspect_account", None)
            if not inspect:
                if remaining < args.seconds:
                    raise SetupError("租期未能涵蓋所選輪數，請減少輪數。沒有續租。")
                warm_policy(args.team)
                warm_policy("cpu")
            args.manage = args.network_check = False
            args.vmos_until = time.monotonic() + remaining
            runner.set_device("connecting")
            # Only a confirmed first restore may need the V08 display override.
            with connect(c, runner.update, preserve_geometry=not rental.just_restored, production=True) as phone:
                try:
                    result = self.session(phone, rental, args, inspect, stop)
                except Unrecognized as exc:
                    result = exc
            runner.set_device("leased")
            runner.update("已關閉 VMOS ADB，日租機保留至到期，不會續租。", phase="off")
            if isinstance(result, Unrecognized):
                raise result
            return result
        except (SetupError, Unrecognized):
            raise
        except Exception:
            lease = self.t.handover.get("vmos", {})
            if lease.get("clone_sent") and not lease.get("restored"):
                raise SetupError(RESTORE) from None
            if lease.get("submitted") and not self.t.device:
                raise SetupError(UNSURE) from None
            raise SetupError(FAILED) from None

    def session(self, phone, rental, args, inspect, stop):
        runner = self.runner
        rental.update()
        phone.deadline = args.vmos_until
        runner.set_device("attached")
        runner.update("已接上 VMOS 香港 V08，正在核對遊戲。", phase="login")
        if phone.foreground() != PACKAGE:
            phone.act(dict(op="open_app", package=PACKAGE))
            if stop.wait(7):
                return 0
        if inspect:
            inspect.rental = rental
        elif args.quest_entry.key == "grass":
            args.calibrated.prepare(phone, runner.update, stop)
            args.launch = False
        return asyncio.run((inspect or run_live)(phone, args, stop))
