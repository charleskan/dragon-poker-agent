import asyncio
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import re
import subprocess
from threading import Event
import time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction

from drapo.device import PACKAGE
from drapo.policy import warm_policy
from drapo.registration import Unrecognized
from drapo.stream import SessionGuard, run_live
from .accounts import audit
from .models import Job, Tenant
from .provision import ACCESS, SetupError
from .vmos import Inventory, InventoryError, device_key, require
from .vmos_access import PRICE, authorized

SKU = 13
UNSURE = "未能核對 VMOS 原訂單。請稍後重試，只會查詢同一筆訂單。"
RESTORE = "VMOS 還原結果未明，請在 VMOSCloud 核對原批次。系統不會再次覆寫手機。"
FAILED = "未能核對 VMOS 租期、裝置或連線，已停止。請在 VMOSCloud 核對原機及 ADB 狀態。"
VIDEO_SECONDS = 288


def _valid_stats(data, limit, minimum):
    limits = dict(code=9, fresh=2**31-1, late=2**31-1, span_ms=limit, pts_span_ms=limit+5000,
                  gap_ms=5000, lag_ms=limit, first_ms=8000)
    return (type(data) is dict and data.keys() == limits.keys()
            and all(type(v) is int and 0 <= v <= limits[k] for k, v in data.items())
            and (data["code"] != 0 or data["fresh"] >= 2 and min(data["span_ms"], data["pts_span_ms"]) > minimum))


def valid_video_stats(data):
    return _valid_stats(data, 210000, 180000)


def valid_live_video_stats(data):
    return _valid_stats(data, 630000, 0)


class _LiveGuard:
    def __init__(self, runner, seconds):
        self.runner = runner
        self.timer = SessionGuard(runner.stop, seconds)
        self.deadline = self.timer.begin + seconds
        self.ended = Event()
        self.revoked = False

    def is_set(self):
        return self.revoked or self.timer.is_set() or self.runner.finish.is_set()

    def authorize(self):
        if self.is_set() or self.ended.is_set():
            return False
        try:
            seconds = math.ceil(self.deadline - time.monotonic()) + 25
            self.revoked = self.runner.live_video_allowed(seconds) is not True
        except Exception:
            self.revoked = True
        return not self.is_set() and not self.ended.is_set()


class _VideoGuard:
    def __init__(self, runner, phone):
        self.runner, self.phone = runner, phone
        self.timer = SessionGuard(runner.stop, VIDEO_SECONDS-25)
        self.deadline = self.timer.begin + VIDEO_SECONDS
        self.next_check = 0.
        self.revoked = False

    def is_set(self):
        if self.revoked or self.timer.is_set() or self.runner.finish.is_set():
            return True
        now = time.monotonic()
        if now >= self.next_check:
            try:
                self.revoked = (self.runner.video_probe_allowed(math.ceil(self.deadline-now)) is not True
                                or self.phone.foreground() != PACKAGE)
            except Exception:
                self.revoked = True
            self.next_check = time.monotonic() + 3
        return self.revoked or self.timer.is_set() or self.runner.finish.is_set()


def fingerprint(value):
    require(value)
    return hashlib.sha256(str(value).encode()).hexdigest()


def daily(row, days=1):
    now = time.time() * 1000
    return (row.get("countryCode") == "HK" and row.get("androidVersion") == "13"
            and row.get("configId") == 4 and row.get("configName") == "V08"
            and row.get("isTrialEquipment") is False and row.get("monthTransferSwitch") is False
            and row.get("shareStatus") == "not_sharing" and row.get("authorizeStatus") == "unauthorized"
            and type(row.get("createTime")) is int and type(row.get("signExpirationTime")) is int
            and row["createTime"] <= now < row["signExpirationTime"]
            and days in (1, 30) and abs(row["signExpirationTime"] - row["createTime"] - 86400000 * days) < 2000)


def expiry(row):
    return datetime.fromtimestamp(row["signExpirationTime"] / 1000, timezone.utc).isoformat()


def unique(rows, child, days=1):
    require(child.get("padCode") and child.get("equipmentId") and daily(child, days))
    require(sum(r["padCode"] == child["padCode"] for r in rows) == 1)
    require(sum(str(r["equipmentId"]) == str(child["equipmentId"]) for r in rows) == 1)
    return child


class Client(Inventory):
    _use_active_image = False

    @classmethod
    def worker(cls):
        require(os.getenv("DRAPO_COMPONENT") == "worker")
        config = json.loads(os.environ["VMOS_CREDENTIALS"])
        client = cls(config["access"], config["secret"])
        client.backup = config["backup"]
        client.imports = set(config["imports"])
        require(isinstance(client.backup, str) and client.backup and
                all(re.fullmatch(r"vmos-[0-9a-f]{64}", k) for k in client.imports))
        client._use_active_image = True
        return client

    def post(self, name, **data):
        require(name in ("userPadList", "padDetails", "queryBackupBatch", "createMoneyOrder",
                         "clonePadBackup", "openOnlineAdb", "adb"))
        return self._request(name, "POST", json.dumps(data, separators=(",", ":")))

    def lookup(self, order):
        require(re.fullmatch("dp[0-9a-f]{32}", order))
        return self._request("getOrderByCustomOrderNo", "GET", "customOrderNo=" + order)

    def _verified_backup(self, lease=None):
        if self._use_active_image:
            from .master import active_image
            image = active_image()
            require(isinstance(image, dict) and type(image.get("generation")) is int and image["generation"] >= 0)
            seed = image["generation"] == 0
            name, template = image.get("name"), image.get("template")
            require((seed or isinstance(name, str) and name) and isinstance(template, str)
                    and re.fullmatch("[0-9a-f]{64}", template))
        else:
            seed, template = True, fingerprint(self.backup)
        if lease is not None:
            require(lease.get("template") == template)
        key = self.verify_backup(backup_id=self.backup) if seed else self.verify_backup(name)
        require(fingerprint(key) == template)
        return key, template

    def offer(self, days=1):
        _, template = self._verified_backup()
        day = self.day_offer() if days == 1 else self.quote(days)
        require(day.price_cents > 0 and (days == 30 or day.sku == SKU and day.price_cents == PRICE))
        return {"price": day.price_cents, "sku": day.sku, "balance": day.balance_cents, "stock": day.in_stock,
                "available": day.in_stock and not day.shortfall_cents, "template": template}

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
            offer = None
        return dict(devices=devices, offer=offer)

    def resolve(self, key, lease):
        require(key and (key in self.imports if lease.get("imported") else
                         lease.get("order") and lease.get("assigned") == key))
        rows = self.post("userPadList")
        self.days = lease.get("days", 1)
        item, = [r for r in rows if daily(r, self.days) and device_key(r) == key]
        unique(rows, item, self.days)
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
                require(device_key(unique(rows, item, getattr(self, "days", 1))) == self.key and item["status"] == 1)
                return
            self.stop.wait(5)
        raise SetupError("VMOS 子機仍未上線，請稍後接續原機。")


def check_worker():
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


def _confirmed_transfer(lease):
    return all(lease.get(k) is True for k in (
        "restored", "transfer_sent", "transfer_ack_sent", "transfer_confirmed", "download_sent"))


def _returning(runner):
    return getattr(runner, "result_from", None) is not None or getattr(runner, "return_after", None) is not None


class Rental:
    def __init__(self, tenant, runner, client):
        self.t, self.runner, self.client = tenant, runner, client
        self.stop = client.stop = runner.stop
        self.just_restored = False
        self.operator_probe = None
        self.operator_panel = None
        self.operator_reference = None
        self.operator_calendar = None
        self.result_from = getattr(runner, "result_from", None)
        self.return_after = getattr(runner, "return_after", None)
        self.result_claimed = False
        if self.result_from is not None and not hasattr(runner, "result_claimed"):
            runner.result_claimed = False

    @property
    def lease(self):
        return self.t.handover["vmos"]

    def return_allowed(self, seconds=0, *, claim=False):
        try:
            self.update(result_seconds=seconds, claim_result=claim)
            return True
        except Exception:
            return False

    def update(self, *, record=False, device=None, event=None, login_prompt=None,
               result_seconds=None, claim_result=False, **changes):
        from .imports import occupied
        from . import pool

        require("login_prompts" not in changes)
        with transaction.atomic():
            if any(changes.get(k) for k in ("submitted", "clone_sent", "transfer_sent")):
                from . import dispatch
                from .models import MasterImage
                dispatch.lock()
                if MasterImage.blocked():
                    if changes.get("submitted"):
                        self.runner.pool_unavailable = True
                    raise SetupError(dispatch.UPDATE_REQUIRED)
            t = Tenant.objects.select_for_update().get(pk=self.t.pk)
            job = Job.objects.select_for_update(of=("self",)).select_related("actor").get(
                pk=self.runner.job_id, tenant=t)
            lease = t.handover.get("vmos")
            if (t.provider != "vmos" or t.device != self.t.device or t.revision != self.t.revision
                    or lease != self.lease or job.action != self.runner.action):
                raise SetupError(ACCESS)
            if (_returning(self) or _returning(self.runner) or pool.result_request(job)
                    or result_seconds is not None or claim_result):
                from .models import MasterImage

                runner = self.runner
                seconds = 0 if result_seconds is None else result_seconds
                require(type(seconds) is int and seconds >= 0 and not self.stop.is_set()
                        and not (record or device or changes or event or login_prompt or self.just_restored)
                        and type(self.result_from) is str and self.result_from == runner.result_from == job.options.get("resultFrom")
                        and self.return_after == getattr(runner, "return_after", None) == job.options.get("returnAfter")
                        and job.execution and job.execution == runner.execution and t.signature == self.t.signature
                        and runner.same_slot == job.options.get("sameSlot") and runner.action == "sync"
                        and runner.vmos_transfer is False and runner.vmos_download is False
                        and runner.upgrade is False and runner.recheck_transfer is None
                        and runner.recheck_home is False and runner.resume_login is False
                        and runner.operator_receipt is None and runner.calendar_receipt is None
                        and type(runner.worker_until) in (int, float) and runner.worker_until > time.monotonic() + seconds
                        and ("resultClaimed" in job.options) is self.result_claimed is runner.result_claimed
                        and not MasterImage.blocked() and pool.result_granted(t, job, seconds))
                if claim_result:
                    require(not self.result_claimed)
                    job.options["resultClaimed"] = True
                    job.save(update_fields=["options", "updated"])
                    self.result_claimed = runner.result_claimed = True
                return
            if (not record and (self.stop.is_set() or not job.active or job.stop or not job.actor
                    or job.result != "running" or not job.execution
                    or job.execution != getattr(self.runner, "execution", job.execution)
                    or not authorized(job, t))):
                raise SetupError(ACCESS)
            previous = getattr(self.runner, "recheck_transfer", None)
            receipt = getattr(self.runner, "operator_receipt", None)
            home = getattr(self.runner, "recheck_home", False) is True
            login = getattr(self.runner, "resume_login", False) is True
            if login or "resumeLogin" in job.options or "resumeLogin" in job.detail:
                require(login and home and job.options.get("resumeLogin") is True
                        and job.detail.get("resumeLogin") is True and not self.just_restored)
            calendar = getattr(self.runner, "calendar_receipt", None)
            if (calendar is not None or self.operator_calendar is not None
                    or "calendarReceipt" in job.options or "calendarReceipt" in job.detail):
                from .jobs import valid_calendar_receipt
                require(login and valid_calendar_receipt(calendar) and job.request_key
                        and job.options.get("calendarReceipt") == job.detail.get("calendarReceipt") == calendar
                        and 0 <= job.created.timestamp() - calendar["at"] <= 120)
                evidence = str(job.request_key), calendar["proof"]
                if self.operator_calendar is None:
                    require(login_prompt is None)
                    self.operator_calendar = evidence
                require(self.operator_calendar == evidence)
            if home or "recheckHome" in job.options or "recheckHome" in job.detail:
                require(home and previous and job.options.get("recheckHome") is True
                        and job.detail.get("recheckHome") is True and receipt is None
                        and self.runner.vmos_transfer is False and self.runner.vmos_download is False
                        and _confirmed_transfer(lease) and not lease.get("imported")
                        and changes.keys() <= {"installed_code", "verified"}
                        and ("verified" not in changes or
                             changes["verified"] is True and lease.get("verified", False) is False))
            if (receipt is not None or self.operator_probe is not None or "operatorProbe" in job.options
                    or "operatorReceipt" in job.options or "operatorReceipt" in job.detail):
                from .jobs import operator_receipt_probe, valid_operator_receipt
                route = job.options.get("operatorProbe")
                require(previous and valid_operator_receipt(receipt)
                        and route in ("button_text", "panel_crossing") and self.operator_probe in (None, route)
                        and ("proof" not in receipt or route == "panel_crossing")
                        and all(data.get("operatorReceipt") == receipt and valid_operator_receipt(data["operatorReceipt"])
                                for data in (job.options, job.detail)))
                panel = (str(job.request_key), receipt["proof"]) if "proof" in receipt else None
                if self.operator_probe is None:
                    checked = operator_receipt_probe(t, previous, receipt, current=job)
                    require(not changes.get("transfer_ack_sent") and checked and checked[0] == route)
                    self.operator_probe, self.operator_reference = checked
                    self.operator_panel = panel
                else:
                    require(self.operator_panel == panel)
            if previous is not None or "recheckTransfer" in job.options:
                opts = job.options
                require(previous and opts.get("recheckTransfer") == previous and job.action == "sync"
                        and t.pool and t.signature and opts.get("testRun") is True
                        and opts.get("slot") == opts.get("sameSlot") == self.runner.same_slot
                        and opts.get("vmosDownload") is (not home) and opts.get("vmosTransfer") is False
                        and opts.get("rentVmos") is False and not job.command and not device and not record
                        and changes.keys() <= {"installed_code", "transfer_ack_sent", "transfer_confirmed",
                                               "download_sent", "verified"})
                if changes.get("transfer_confirmed"):
                    require(lease.get("transfer_ack_sent") is True)
                if changes.get("download_sent") or changes.get("verified"):
                    require(lease.get("transfer_confirmed") is True)
            if login_prompt is not None:
                from .vmos_panels import LOGIN_PROMPTS
                sent = lease.get("login_prompts", [])
                require(login and not changes and not event and lease.get("verified", False) is False
                        and type(login_prompt) is str and login_prompt in LOGIN_PROMPTS
                        and type(sent) is list and all(type(k) is str and k in LOGIN_PROMPTS for k in sent)
                        and len(set(sent)) == len(sent) and login_prompt not in sent)
                prompts = [*sent, login_prompt]
                require("reward_ack" not in prompts or "reward" in prompts[:prompts.index("reward_ack")])
                changes["login_prompts"] = prompts
                event = f"準備操作一次免費登入提示 · {login_prompt}"
            if not changes and not device:
                return
            if "transfer_ack_sent" in changes:
                require(changes["transfer_ack_sent"] is True and lease.get("restored") is True
                        and lease.get("transfer_sent") is True and not lease.get("transfer_confirmed")
                        and not lease.get("transfer_ack_sent") and not record)
            for marker, permission in (("transfer_sent", "vmosTransfer"), ("download_sent", "vmosDownload")):
                if changes.get(marker) and (lease.get(marker) or not lease.get("restored")
                                            or job.options.get(permission) is not True):
                    raise SetupError(ACCESS)
            require("play_update_sent" not in changes)
            if t.pool:
                from .models import PoolSlot
                slot = PoolSlot.objects.select_for_update().get(pk=job.options["slot"], state="busy",
                                                               tenant=t, job=job, device=t.device)
                require(lease["order"] == "dp" + slot.pk.hex and lease["template"] == slot.template
                        and lease["days"] == slot.days and lease["sku"] == slot.sku
                        and lease["price"] == slot.price and not lease.get("imported"))
                if login_prompt is not None:
                    require(slot.expires and slot.expires.timestamp() > time.time()
                            and lease.get("expires") == slot.expires.isoformat() and lease.get("assigned") == slot.device)
                    if calendar is not None:
                        require(login_prompt == "bonus" and 0 <= time.time() - calendar["at"] <= 240)
                if receipt is not None and changes.get("transfer_ack_sent"):
                    checked = operator_receipt_probe(t, previous, receipt, current=job)
                    require(checked == (self.operator_probe, self.operator_reference)
                            and 0 <= time.time() - receipt["at"] <= 180)
                if changes.get("transfer_confirmed"):
                    require(lease.get("transfer_sent") and not lease.get("transfer_confirmed"))
                if changes.get("submitted"):
                    require(not lease.get("submitted") and not slot.device and slot.owner_id is None
                            and slot.sponsor_id == job.actor_id and t.pool.get("automatic")
                            and t.pool.get("saved") and slot.days == 1 and slot.sku == SKU
                            and slot.price == PRICE and slot.approved_until is None)
                if changes.get("clone_sent"):
                    require(not lease.get("clone_sent") and not lease.get("restored")
                            and t.device and t.device == slot.device)
                if changes.get("verified"):
                    require(lease.get("restored") and lease.get("transfer_sent"))
                    if not t.character and not t.signature:
                        require(job.action == "link" and t.confirmed_personal_transfer)
            elif job.action != "link" or not t.vmos_setup or lease.get("imported"):
                raise SetupError(ACCESS)
            if changes.get("submitted") and (job.options.get("rentVmos") is not True or
                                              (not t.pool and t.vmos_setup != "new") or t.device):
                raise SetupError(ACCESS)
            if device:
                if t.device or device in occupied():
                    raise SetupError(ACCESS)
                if t.pool:
                    slot.device = device
                    slot.expires = datetime.fromisoformat(changes["expires"])
                    slot.save()
                t.device = device
                t.revision += 1
            t.handover["started"] = True
            lease.update(changes)
            t.save(update_fields=["device", "handover", "revision"])
            if event:
                audit(job.actor, event, t)
            self.t.device, self.t.revision, self.t.handover = t.device, t.revision, t.handover

    def check(self):
        self.update()
        require((self.t.pool.get("bound") or self.t.pool.get("saved")) and self.lease.get("restored")
                and not self.lease.get("transfer_sent") and not self.lease.get("verified"))

    def receive(self, until, pause, ready):
        from .pool_secret import read
        self.check()
        require(time.monotonic() < until)
        return read(self.t)

    def buy(self):
        client = self.client
        days = self.lease.get("days", 1)
        sku, price = self.lease.get("sku", SKU), self.lease.get("price", PRICE)
        offer = client.offer(days)
        if (not offer["available"] or offer["template"] != self.lease["template"]
                or offer["price"] != price or offer["sku"] != sku):
            self.runner.pool_unavailable = True
            raise SetupError("VMOS 備份、庫存或餘額已改變，沒有下單。")
        order = self.lease["order"]
        require(re.fullmatch("dp[0-9a-f]{32}", order))
        rows = client.post("userPadList")
        prior = {k: [fingerprint(r[k]) for r in rows] for k in ("padCode", "equipmentId")}
        self.update(submitted=True, prior=prior, requested=int(time.time()),
                    event=f"確認租用一部香港 VMOS V08 · US${price/100:g} · {days} 日 · 不續租")
        self.runner.update("已核對報價及備份，正在租用一部香港 V08。", phase="rent")
        try:
            return client.post("createMoneyOrder", customOrderNo=order, goodId=sku, goodNum=1,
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
        require(order["payPrice"] == self.lease.get("price", PRICE) and order["goodNum"] == 1 and order["orderStatus"] == 1)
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
                unique(rows, child, self.lease.get("days", 1))
                require(fingerprint(child["padCode"]) not in prior["padCode"]
                        and child["createTime"] / 1000 >= self.lease["requested"] - 10
                        and (not equipment.get("padCode") or equipment["padCode"] == child["padCode"]))
                key = device_key(child)
                require(key not in self.client.imports)
                self.update(record=True, device=key, assigned=key, expires=expiry(child),
                            event="已核對並綁定 VMOS 子機")
                return
            if self.stop.wait(5):
                break
        raise SetupError(UNSURE)

    def restore(self):
        c = self.client
        if not self.lease.get("clone_sent"):
            require(self.t.device == self.lease["assigned"] and self.t.device not in c.imports)
            c.ready()
            backup, _ = c._verified_backup(self.lease)
            self.update(clone_sent=True, event="將已核對 VMOS 備份還原至本訂單子機")
            self.runner.update("正在還原已預裝 Dragon Poker 的 V08 備份。", phase="restore")
            batch = c.post("clonePadBackup", vcPadBackupList=[{"backupId": backup}],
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
        pinned = getattr(self.runner, "same_slot", None)
        if self.result_from is not None:
            require(pinned and self.lease.get("verified") is True)
        if pinned:
            require(self.t.pool and self.t.device and self.lease.get("assigned") == self.t.device
                    and self.lease.get("order") == "dp" + pinned.replace("-", "")
                    and self.lease.get("restored") and self.lease.get("submitted")
                    and self.lease.get("batch") and self.lease.get("clone_sent")
                    and not self.lease.get("imported") and self.t.device not in self.client.imports)
            resolved = self.client.resolve(self.t.device, self.lease)
            if self.result_from is not None:
                require(resolved.get("status") == 1 and self.client.key == self.t.device)
            if self.runner.action == "link" or not self.lease.get("verified"):
                batch = self.client.post("queryBackupBatch", batchId=self.lease["batch"])
                item, = batch["items"]
                require(batch["taskStatus"] == 2 and not batch.get("failCount")
                        and batch["successCount"] == 1 and item["status"] == 2
                        and item["padCode"] == self.client.pad
                        and (not item.get("backupId") or fingerprint(item["backupId"]) == self.lease["template"]))
            self.update()
            self.runner.update("已核對原機及還原紀錄，沒有新租或再次還原。", phase="check")
            return
        if self.t.vmos_setup == "uncertain":
            raise SetupError(RESTORE)
        if not self.t.device:
            require(self.t.pool or self.t.vmos_setup in ("new", "locate") and self.runner.action == "link")
            result = self.buy() if not self.lease.get("submitted") else None
            self.locate(result)
        self.update()
        self.client.resolve(self.t.device, self.lease)
        if not self.lease.get("imported") and not self.lease.get("restored"):
            require(self.t.pool or self.t.vmos_setup and self.runner.action == "link")
            self.restore()
        self.update()


class _HomeReader:
    __slots__ = ("__phone",)
    screen_log = None

    def __init__(self, phone):
        phone.screen_log = None
        self.__phone = phone

    def pin(self):
        self.__phone.pin()

    def foreground(self):
        return self.__phone.foreground()

    def check_game(self):
        self.__phone.check_game()

    def observe(self):
        return self.__phone.observe()

    def cmd(self, *args):
        if args == ("shell", "dumpsys", "input_method"):
            return self.__phone.cmd("shell", "dumpsys", "input_method")
        if args == ("shell", "dumpsys", "package", PACKAGE):
            return self.__phone.cmd("shell", "dumpsys", "package", PACKAGE)
        raise Unrecognized("原機核身只可讀取遊戲狀態。")


class _LoginReader(_HomeReader):
    __slots__ = ("__act", "__rental", "checks_on_observe")

    def __init__(self, phone, rental):
        from scripts.vmos_android import V08

        super().__init__(phone)
        self.__act = phone.act
        self.__rental = rental
        self.checks_on_observe = type(phone) is V08

    def login_tap(self, kind, *, frame, before_input):
        from .vmos_panels import BUTTONS, LOGIN_PROMPTS

        if type(kind) is not str or kind not in LOGIN_PROMPTS:
            raise Unrecognized("未能核對免費登入提示，沒有操作。")
        x, y = BUTTONS[kind]

        def commit():
            before_input()
            self.__rental.update(login_prompt=kind)
            before_input()

        return self.__act(dict(op="tap", x=2*x, y=2*y), frame=frame, before_input=commit)


@contextmanager
def handset(rental, *, deadline=None):
    from scripts.vmos_android import connect
    runner = rental.runner
    home = getattr(runner, "recheck_home", False) is True
    if home:
        require(not rental.just_restored and deadline is not None and time.monotonic() < deadline)
    with ExitStack() as stack:
        for attempt in range(3):
            rental.update()
            try:
                phone = stack.enter_context(connect(rental.client, runner.update,
                                                    preserve_geometry=not rental.just_restored, production=True))
                break
            except (InventoryError, OSError, subprocess.SubprocessError) as exc:
                stage = getattr(rental.client, "connection_stage", "連線")
                if (not rental.t.pool or _returning(runner)
                        or attempt == 2 or rental.stop.is_set()
                        or stage not in ("開啟連線", "取得連線資料", "ADB 啟動", "SSH 連線", "ADB 連線")
                        or not getattr(rental.client, "adb_closed", False)):
                    raise SetupError(f"原機{stage}失敗，未進入遊戲。") from exc
                runner.update(f"原機{stage}失敗，正在重試同一部手機（{attempt+1}/2）。", phase="login")
                if rental.stop.wait(5 * (attempt + 1)):
                    raise SetupError("已停止連線。")
                rental.client.resolve(rental.t.device, rental.lease)
            except Exception as exc:
                stage = getattr(rental.client, "connection_stage", "連線")
                raise SetupError(f"原機{stage}失敗，未進入遊戲。") from exc
        if home:
            phone.deadline = deadline
            phone = _LoginReader(phone, rental) if getattr(runner, "resume_login", False) is True else _HomeReader(phone)
        yield phone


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

    def _video_probe(self, phone, rental, args):
        runner = self.runner
        data = runner.current
        log = getattr(args, "screen_log", None)
        confirmed = runner.router.counts.get("nav_menu_confirmed")
        if (type(data) is not dict or log is None or runner.action != "run" or not self.t.pool or rental.just_restored
                or rental.lease.get("verified") is not True or rental.lease.get("assigned") != self.t.device
                or runner.round_offset or runner.leg_count != 1 or args.runs != 1
                or getattr(runner, "pool_conflict", False) or getattr(runner, "operator_receipt", None) is not None
                or type(confirmed) is not int or confirmed < 1
                or runner.router.counts.get("agentInputs") or log is not runner.screen_log or log.failed is not False
                or log.trace_selection is not True or log.round != "1" or log.job_id != runner.job_id
                or log.execution != runner.execution or getattr(getattr(args, "visual_route", None), "identity", None) is not args.identity
                or data.get("phase") != "returned" or data.get("id") != args.quest or "videoStats" in data
                or any(type(data.get(k)) is not int for k in ("count", "done", "sent", "verified"))
                or data["count"] != 1 or data["done"] != 1 or not data["sent"] == data["verified"] > 0
                or type(data.get("victories", 0)) is not int):
            return
        outcome = runner.neutral_returned, runner.loss_returned, data.get("victories", 0)
        if (type(runner.neutral_returned) is not bool or type(runner.loss_returned) is not bool
                or outcome not in ((True, False, 0), (False, True, 0), (False, False, 1))
                or data.get("outcome_unknown", False) is not runner.neutral_returned
                or runner.neutral_returned and runner.neutral_conflict):
            return
        try:
            from scripts.vmos_video import observe_video
            guard = _VideoGuard(runner, phone)
            if (log._latest is None or args.identity.owns(log._latest) is not True
                    or min(args.vmos_until, phone.deadline) < guard.deadline):
                return
        except Exception:
            return
        deadline, screen_log = phone.deadline, phone.screen_log
        phone.screen_log = None
        try:
            if guard.is_set():
                return
            phone.deadline = guard.deadline
            try:
                stats = observe_video(phone, guard)
            except Exception:
                stats = None
            if valid_video_stats(stats):
                data["videoStats"] = stats.copy()
                if stats["code"] != 8:
                    return
            runner.pool_conflict = True
            runner.pool_closed = False
            raise SetupError(FAILED)
        finally:
            phone.deadline, phone.screen_log = deadline, screen_log

    def _run_video(self, phone, args):
        from scripts.vmos_video import live_video
        from .menu_session import NavigationIncomplete

        runner = self.runner
        guard = _LiveGuard(runner, args.seconds)
        if (guard.deadline + 25 > min(args.vmos_until, runner.worker_until) or not guard.authorize()):
            raise NavigationIncomplete("串流授權或時間不足，未開始操作。")
        stats = dict(code=8, fresh=0, late=0, span_ms=0, pts_span_ms=0, gap_ms=0, lag_ms=0, first_ms=0)
        args.live_source = live_video(phone, guard, stats)
        phone.live_guard = guard
        try:
            completed = asyncio.run(run_live(phone, args, guard))
        except Unrecognized:
            raise
        except Exception:
            if args.live_source is not None:
                raise NavigationIncomplete("未能核對原角色，沒有操作。") from None
            if stats.get("code") == 9:
                raise NavigationIncomplete("串流未能正常運作，已確認關閉。") from None
            raise Unrecognized("串流已中斷，未再次操作。") from None
        finally:
            guard.ended.set()
            if args.live_source is None:
                valid = valid_live_video_stats(stats)
                if valid:
                    runner.current["liveVideoStats"] = stats.copy()
                if not valid or stats["code"] == 8:
                    runner.pool_conflict = True
                    runner.pool_closed = False
                    raise SetupError(FAILED)
        return completed

    def prepare_image(self, rental):
        from . import master, pool
        from .vmos_update import installed_version

        if not rental.just_restored:
            if not self.t.pool or (rental.lease.get("verified") and not getattr(self.runner, "upgrade", False)):
                return None
        image = master.active_image()
        if "version_code" not in image:
            return None
        target = image["game_version"], image["version_code"]
        if rental.just_restored or not rental.lease.get("verified"):
            return target

        with handset(rental) as phone:
            try:
                actual = installed_version(phone)
            except Unrecognized:
                actual = None
        if actual is None:
            raise pool.RecoveryRequired("未能核對原機遊戲版本，已保留原機。")
        if actual[1] >= target[1]:
            rental.update(installed_code=actual[1])
            return None
        if not pool.refresh_after_probe(rental, actual[1]):
            return None
        rental.prepare()
        return target

    def run(self, args, stop):
        from drapo.quests import CATALOGUE
        from . import pool
        from .vmos_route import V08Identity
        from .vmos_update import verify_installation, UpdateRequired
        runner = self.runner
        try:
            if runner.action == "run" and (
                    not isinstance(args.identity, V08Identity) or args.identity.raw != bytes(self.t.signature or b"")
                    or args.quest_entry.key != args.quest
                    or args.quest == "grass" and args.quest_entry != CATALOGUE["grass"]):
                raise SetupError("未能核對角色或關卡，已停止。")
            home = getattr(runner, "recheck_home", False) is True
            returning = _returning(runner)
            if getattr(runner, "resume_login", False) is True:
                require(home)
            if returning:
                from .vmos_visit import VmosVisit
                require(settings.CLOUD and runner.action == "sync" and type(runner.result_from) is str
                        and self.t.pool and self.t.signature
                        and runner.same_slot and runner.tenant is self.t and runner.stop is stop
                        and not hasattr(runner, "_worker_session") and not runner.allow_codex
                        and not runner.allow_restart and not runner.allow_resource
                        and isinstance(args.identity, V08Identity) and args.identity.raw == bytes(self.t.signature)
                        and isinstance(args.inspect_account, VmosVisit) and args.inspect_account.identity is args.identity)
            elif home or getattr(runner, "recheck_transfer", None) is not None:
                from .vmos_visit import VmosVisit
                lease = self.t.handover["vmos"]
                require(runner.recheck_transfer and runner.action == "sync" and runner.same_slot
                        and self.t.pool and self.t.signature
                        and runner.vmos_transfer is False and runner.vmos_download is (not home)
                        and isinstance(args.identity, V08Identity) and args.identity.raw == bytes(self.t.signature)
                        and isinstance(args.inspect_account, VmosVisit) and args.inspect_account.identity is args.identity
                        and lease.get("transfer_sent") is True and lease.get("verified", False) is False)
                if home:
                    require(_confirmed_transfer(lease) and not lease.get("imported")
                            and getattr(runner, "operator_receipt", None) is None)
                else:
                    require(all(lease.get(key, False) is False for key in (
                        "transfer_confirmed", "transfer_ack_sent", "download_sent")))
            elif self.t.pool:
                from . import pool_secret
                pool_secret.read(self.t).clear()
            c = Client.worker()
            rental = Rental(self.t, runner, c)
            rental.prepare()
            try:
                target = None if returning else self.prepare_image(rental)
            except pool.RecoveryRequired as exc:
                runner.set_device("leased")
                runner.pool_closed = True
                runner.update(exc.message, phase="off")
                raise SetupError(exc.message) from None
            remaining = int(c.expires - time.time()) - 90
            if remaining < 120:
                raise SetupError("VMOS 租期即將結束，沒有開啟 ADB 或續租。")
            inspect = getattr(args, "inspect_account", None)
            if not inspect:
                if remaining < args.seconds and not self.t.pool:
                    raise SetupError("租期未能涵蓋所選輪數，請減少輪數。沒有續租。")
                warm_policy(args.team)
                warm_policy("cpu")
            args.manage = args.network_check = False
            args.vmos_until = time.monotonic() + remaining
            if returning:
                args.vmos_until = min(args.vmos_until, runner.worker_until)
                require(rental.return_allowed(60))
            runner.set_device("connecting")
            with handset(rental, deadline=args.vmos_until) as phone:
                try:
                    if target:
                        verify_installation(phone, rental, target)
                    result = self.session(phone, rental, args, inspect, stop)
                except Unrecognized as exc:
                    result = exc
            report = getattr(runner, "tier_revisit", None)
            uncertain = type(report) is dict and report.get("status") == "uncertain"
            runner.set_device("unknown" if uncertain else "leased")
            runner.pool_closed = True
            runner.update("回查後未確認裝置畫面，已關閉 VMOS ADB。" if uncertain else "已關閉 VMOS ADB，不會續租。", phase="off")
            if isinstance(result, UpdateRequired) and rental.lease.get("verified"):
                raise SetupError(str(result))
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
        from scripts.vmos_android import V08

        runner = self.runner
        first = not hasattr(runner, "_worker_session")
        runner._worker_session = None
        rental.update()
        if _returning(runner):
            from .game_memory import game_version
            from .result_return import return_results

            log = args.screen_log
            require(first and settings.CLOUD and type(phone) is V08 and type(rental) is Rental
                    and rental.runner is runner and rental.t is self.t and rental.client.key == self.t.device
                    and runner.action == "sync" and inspect and inspect is args.inspect_account
                    and runner.stop is stop and args.identity is inspect.identity
                    and args.identity.raw == bytes(self.t.signature) and args.visual_route.identity is args.identity
                    and args.visual_route.memory is runner.memory and log is runner.screen_log
                    and log.job_id == runner.job_id and log.execution == runner.execution)
            runner.memory.set_version(game_version(self.t))
            log.game = getattr(runner.memory, "game", None)
            phone.screen_log, phone.deadline = log, args.vmos_until
            runner.set_device("attached")
            runner.update("已連接原機，正在核對結算。", phase="check")
            if phone.foreground() != PACKAGE:
                raise Unrecognized("遊戲不在前景，未啟動或操作。")
            runner.return_allowed = rental.return_allowed
            runner.claim_return = lambda: rental.return_allowed(20, claim=True)
            result = return_results(phone, rental, args, stop)
            if not rental.return_allowed():
                raise Unrecognized("未能核實原機結算工作。")
            return result
        if (first and settings.CLOUD and type(phone) is V08 and type(rental) is Rental
                and rental.runner is runner and rental.t is self.t and self.t.pool and not inspect
                and runner.action == "run" and getattr(runner, "trace_selection", False) is True
                and runner.round_offset == 0 and runner.leg_count == args.runs == 1
                and runner.allow_codex is False and args.router is runner.router and runner.router.agent is None
                and getattr(runner, "operator_receipt", None) is None):
            runner._worker_session = runner.job_id, runner.execution, rental.lease.get("order"), self.t.device
        resume = getattr(runner, "recheck_transfer", None) is not None
        home = getattr(runner, "recheck_home", False) is True
        live = getattr(runner, "live_video", False) is True
        if live:
            data, log = runner.current, getattr(args, "screen_log", None)
            if (inspect or resume or home or not self.t.pool or runner.action != "run" or not getattr(runner, "same_slot", None)
                    or rental.just_restored or rental.lease.get("verified") is not True
                    or rental.lease.get("assigned") != self.t.device or runner.round_offset
                    or runner.leg_count != 1 or args.runs != 1 or getattr(runner, "video_probe", False)
                    or getattr(runner, "seek_shortage", False) or getattr(runner, "operator_receipt", None) is not None
                    or runner.router.counts.get("agentInputs") or not log or log is not runner.screen_log
                    or log.trace_selection is not True or log.job_id != runner.job_id or log.execution != runner.execution
                    or args.visual_route.identity is not args.identity or type(data) is not dict or data.get("id") != args.quest
                    or any(type(data.get(k)) is not int or data[k] != n
                           for k, n in (("count", 1), ("done", 0), ("sent", 0), ("verified", 0)))
                    or "liveVideoStats" in data or hasattr(args, "live_source")):
                raise Unrecognized("串流只限本人原機首次單局。")
        login = getattr(runner, "resume_login", False) is True
        if home or login:
            require(home and type(phone) is (_LoginReader if login else _HomeReader)
                    and resume and runner.action == "sync" and self.t.pool and inspect
                    and rental.lease.get("verified", False) is False)
        else:
            if log := getattr(args, "screen_log", None):
                from .game_memory import game_version
                runner.memory.set_version(game_version(self.t))
                if getattr(runner, "track_memory", False) is True:
                    from .experiment import start_memory
                    start_memory(runner)
                log.game = getattr(runner.memory, "game", None)
                if not resume:
                    phone.screen_log = log
            if resume:
                phone.screen_log = None
            phone.deadline = args.vmos_until
        runner.set_device("attached")
        runner.update("已接上 VMOS 香港 V08，正在核對遊戲。", phase="login")
        if phone.foreground() != PACKAGE:
            if live:
                raise Unrecognized("遊戲不在前景，未啟動串流。")
            require(not resume)
            phone.act(dict(op="open_app", package=PACKAGE))
            if stop.wait(7):
                return 0
        if self.t.pool and runner.action != "link":
            from .vmos_visit import VmosVisit
            if not rental.lease.get("verified"):
                recheck = (runner.action == "events" and getattr(runner, "same_slot", None)
                           and not runner.vmos_transfer and not runner.vmos_download
                           and rental.lease.get("transfer_sent") is True
                           and rental.lease.get("transfer_confirmed") is True)
                require(args.identity and (resume or recheck or runner.vmos_transfer and rental.just_restored))
                visit = inspect if resume else VmosVisit(args.identity, runner.update, character=self.t.character)
                visit.runner, visit.rental = runner, rental
                visit.phone, visit.args, visit.cancel = phone, args, stop
                visit.guard = SessionGuard(stop, min(1800, args.vmos_until-time.monotonic()))
                visit.sequence = None
                if resume and not home:
                    from .vmos_transfer import Transfer
                    Transfer(visit).resume_complete()
                    require(rental.lease.get("transfer_ack_sent") is True and rental.lease.get("transfer_confirmed") is True)
                    phone.screen_log = log
                visit.bind()
                require(rental.lease.get("verified") is True)
                if resume:
                    rental.update()
                    return 1
            rental.update()
            if not inspect:
                from .vmos_update import check_prompt
                check_prompt(phone, rental)
                budget = int(args.vmos_until - time.monotonic()) - 200
                per_round = 480 if args.quest_entry.event else 360
                if budget < per_round:
                    raise SetupError("租期不足以安全完成一輪，沒有出發。")
                args.runs = min(args.runs, budget // per_round)
                runner.pool_drain = args.runs < runner.leg_count
                args.seconds = 150 + args.runs * per_round
                args.pool_guard = True
        if inspect:
            inspect.rental = rental
            return asyncio.run(inspect(phone, args, stop))

        args.launch = False
        if live:
            return self._run_video(phone, args)
        guard = None
        if (runner._worker_session and getattr(runner, "tier_revisit_enabled", False) is True
                and getattr(runner, "tier_preflight", False) is True
                and not (resume or home or login or getattr(runner, "video_probe", False)
                         or getattr(runner, "seek_shortage", False))):
            guard = SessionGuard(stop, args.seconds)
        completed = asyncio.run(run_live(phone, args, stop))
        if getattr(runner, "video_probe", False) is True and type(completed) is int and completed == 1:
            self._video_probe(phone, rental, args)
        elif guard is not None and type(completed) is int and completed == 1 and runner.neutral_returned is True:
            from .tier_revisit import revisit_tier
            revisit_tier(phone, rental, args, guard)
        return completed
