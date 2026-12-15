"""Provision a dedicated first cloud phone without cloning another tenant's game."""

import asyncio
import re
import time

from django.db import transaction

from drapo.device import Clousd, CreationRefused, DeviceNotListed, TemporaryReadError
from drapo.quests import select_route
from drapo.route import known_route
from scripts.dashboard import cents
from scripts.farm import session

from .accounts import allowed, audit
from .models import Job, Tenant


class SetupError(RuntimeError):
    """Only messages written here are suitable for an operator."""


UNKNOWN = "未能確定 Clousd 的建立結果。請按預留名稱核對控制台並關機。重試只會尋找同一部手機。"
BUSY = "無法核對專屬手機或手機正在使用。請在 Clousd 核對並關機，不會再建立新機。"
ACCESS = "裝置預留或持有人權限已變更，沒有繼續操作。"
READ_ERRORS = (RuntimeError, OSError, KeyError, ValueError, TypeError, AttributeError)


def safe_name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}", value)


def unique_device(rows, label, expected=None):
    if not isinstance(rows, list) or not all(isinstance(d, dict) for d in rows):
        raise SetupError(UNKNOWN)
    matches = [d for d in rows if d.get("label") == label]
    if not matches:
        return None
    item = matches[0]
    name = item.get("name")
    if (
        len(matches) != 1
        or not safe_name(name)
        or (expected and name != expected)
        or sum(d.get("name") == name for d in rows) != 1
        or item.get("kind", "cloud") != "cloud"
        or item.get("burner")
        or str(item.get("android", "14")) != "14"
    ):
        raise SetupError(BUSY)
    return item


class FirstBoot:
    def __init__(self, tenant, runner, key):
        self.tenant = tenant
        self.runner = runner
        self.key = key
        self.account = Clousd(key)
        self.stop = runner.stop
        self.label = tenant.label

    def job(self):
        job = Job.objects.select_related("tenant", "actor").get(pk=self.runner.job_id)
        t = job.tenant
        if (
            not job.active
            or job.action != "link"
            or job.actor_id != t.enrollee_id
            or t.pk != self.tenant.pk
            or t.revision != self.tenant.revision
            or t.device != self.tenant.device
            or t.label != self.label
            or not t.cloud_setup
            or t.handover["cloud_key"] != self.tenant.handover["cloud_key"]
        ):
            raise SetupError(ACCESS)
        return job

    @staticmethod
    def authorized(job):
        return not job.stop and job.actor and job.actor.is_active and allowed(job.actor, job.tenant)

    def fresh_token(self):
        # Commit an intent before the remote POST. A process restart after
        # this boundary may search by the unique label but never replay creation.
        with transaction.atomic():
            job = self.job()
            t = job.tenant
            if t.cloud_setup != "new" or self.stop.is_set() or not self.authorized(job):
                raise SetupError(ACCESS)
            t.handover.update(started=True, submitted=True)
            t.save(update_fields=["handover"])
            self.tenant.handover = t.handover
            audit(job.actor, "向 Clousd 申請專屬新機", t, "日本 · Android 14 · 共用餘額")
            return t.handover["cloud_key"]

    def rejected(self, status):
        # A definite rejection has not allocated a phone. This is the only
        # path that rolls back the intent and allows a new confirmed request.
        with transaction.atomic():
            job = self.job()
            t = job.tenant
            if t.cloud_setup != "locate":
                raise SetupError(ACCESS)
            t.handover.update(started=False, submitted=False)
            t.save(update_fields=["handover"])
            self.tenant.handover = t.handover
            if status is None:
                audit(job.actor, "已在送出前取消建立手機", t)
            else:
                audit(job.actor, "Clousd 拒絕建立手機", t, f"HTTP {status}")

    def attach(self, name):
        from .imports import occupied

        with transaction.atomic():
            job = self.job()
            t = job.tenant
            if t.cloud_setup != "locate" or name in occupied() or not safe_name(name):
                raise SetupError(BUSY)
            # Even a cancelled or revoked job must keep an accepted phone out
            # of the general inventory. Game access is checked separately.
            t.device = name
            t.revision += 1
            t.save(update_fields=["device", "revision"])
            self.tenant.device = name
            self.tenant.revision = t.revision
            audit(job.actor, "為此租戶保留 Clousd 專屬手機", t)
            return self.authorized(job)

    def device(self, name):
        phone = Clousd(self.key, name)
        phone.power_notice = self.runner.power_update
        return phone

    def find(self, previous):
        # A network failure may hide a successful POST. Read only; never
        # choose the first free phone or another tenant's previous phone.
        for delay in (0, 2, 4, 8, 12):
            if delay:
                time.sleep(delay)
            try:
                rows = self.account.devices()
            except READ_ERRORS:
                continue
            item = unique_device(rows, self.label)
            if item and item["name"] not in previous:
                return item["name"]
        raise SetupError(UNKNOWN)

    def locate(self, args):
        if not self.authorized(self.job()):
            raise SetupError(ACCESS)
        item = unique_device(self.account.devices(), self.label)
        if not item:
            raise SetupError(UNKNOWN)
        if item.get("state") != "stopped":
            raise SetupError(BUSY)
        if not self.attach(item["name"]) or self.stop.is_set():
            return 0
        self.runner.update("已找到原請求的專屬手機，沿用同一部手機。")
        return session(self.device(item["name"]), args, self.stop)

    def wait_running(self, phone):
        end = time.monotonic() + 240
        while not self.stop.is_set() and time.monotonic() < end:
            try:
                state = phone.state()
                if state == "running":
                    item = unique_device(self.account.devices(), self.label, phone.name)
                    if item and item.get("state") == "running":
                        return True
                elif state not in ("creating", "starting", "stopped"):
                    raise SetupError("新手機沒有正常啟動，請稍後重試同一部手機。")
            except (DeviceNotListed, TemporaryReadError, OSError):
                pass
            self.stop.wait(4)
        if not self.stop.is_set():
            raise SetupError("新手機啟動逾時，再次引繼會使用這部手機。")
        return False

    def run(self, args):
        t = self.tenant
        if (
            self.runner.action != "link"
            or t.cloud_setup not in ("new", "locate")
            or not args.inspect_account
        ):
            raise SetupError(ACCESS)
        if self.stop.is_set():
            return 0
        if t.cloud_setup == "locate":
            return self.locate(args)
        # Check local inputs and account availability before any billable request.
        args.calibrated = getattr(args, "visual_route", None) or select_route(
            known_route(args.route, "local"), args.quest, entry=args.quest_entry
        )
        before = self.account.call("GET", "/balance")
        if before["balance_cents"] < 1:
            raise SetupError("Clousd 共用餘額不足，沒有建立手機或增值。")
        if "14" not in self.account.call("GET", "/android").get("android", []):
            raise SetupError("目前無法使用 Android 14，沒有建立手機。")
        rows = self.account.devices()
        if any(row.get("label") == self.label for row in rows):
            raise SetupError("Clousd 已有同名手機，沒有建立或接管。請取消預留後重新安排。")
        from .imports import occupied

        previous = occupied() | {d["name"] for d in rows}
        if self.stop.is_set():
            return 0
        self.runner.initial_balance = cents(before["balance"])
        self.runner.update("已核對 Clousd 共用餘額與手機清單。")
        token = self.fresh_token()
        self.runner.set_device("starting", before["balance"])
        self.runner.update("正在建立日本 Android 14 專屬手機，使用 Clousd 共用餘額。", phase="provision")
        if self.stop.is_set():
            self.rejected(None)
            self.runner.set_device("unknown", before["balance"])
            return 0
        try:
            reply = self.account.create_jp_phone(self.label, token)
        except CreationRefused as exc:
            self.rejected(exc.status)
            self.runner.set_device("unknown", before["balance"])
            message = {
                402: "Clousd 共用餘額不足，沒有增值。",
                403: "請檢查 Clousd 金鑰的建立權限。",
                401: "請核對 Clousd 連線與金鑰。",
            }.get(exc.status, "請稍後再試。")
            raise SetupError(f"Clousd 未建立手機（HTTP {exc.status}）。" + message) from None
        except READ_ERRORS:
            reply = {}
        name = reply.get("name") if isinstance(reply, dict) else None
        if (
            not safe_name(name)
            or name in previous
            or reply.get("kind", "cloud") != "cloud"
            or reply.get("label", self.label) != self.label
            or str(reply.get("android", "14")) != "14"
        ):
            self.runner.update("正在按預留名稱核對建立結果，不會重送。", tone="warn")
            name = self.find(previous)
        if name in occupied():
            raise SetupError(BUSY)
        phone = self.device(name)
        running = False
        try:
            if not self.attach(name) or self.stop.is_set():
                return 0
            self.runner.update("已建立新手機，正在等候首次開機。", phase="boot")
            running = self.wait_running(phone)
            if not running or self.stop.is_set() or not self.authorized(self.job()):
                return 0
            self.runner.status("login")
            return asyncio.run(args.inspect_account(phone, args, self.stop))
        finally:
            # POST /devices already powered on the new phone; never issue /start here.
            try:
                self.runner.status("shutdown")
            finally:
                phone.stop_owned(unsettled=not running)
            self.runner.status("off")
            try:
                self.runner.status("balance", balance=self.account.call("GET", "/balance")["balance"])
            except READ_ERRORS:
                self.runner.status("balance_unknown")
