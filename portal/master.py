"""Worker journal for an admin-requested VMOS master replacement.

Provider calls never hold database locks. Only a verified worker-signed record
can authorize a fresh restore or identify a former image for deletion.
"""
from contextlib import contextmanager
from datetime import datetime
import hmac
import json
import os
import re
import secrets

from django.db import transaction
from django.utils import timezone

from . import dispatch
from .accounts import audit
from .master_provider import MasterProvider
from .models import Job, MasterImage, PoolSlot, Tenant
from .vmos import require
from .vmos_runtime import Client, MASTER, fingerprint


def _config():
    require(os.getenv("DRAPO_COMPONENT") == "worker")
    return json.loads(os.environ["VMOS_CREDENTIALS"])


def _seal(kind, payload):
    config = _config()
    key = config.get("poolKey") or config["secret"]
    require(isinstance(key, str) and len(key) >= 24)
    material = ["drapo-master-v1", kind, config["backup"], config.get("masterSource"), payload]
    body = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    return dict(payload, proof=hmac.digest(key.encode(), body, "sha256").hex())


def _check(kind, record):
    data = record.copy()
    proof = data.pop("proof", "")
    require(hmac.compare_digest(proof, _seal(kind, data)["proof"]))
    return data


def _current(record):
    if record == {}:
        return dict(generation=0, name=MASTER, template=fingerprint(_config()["backup"]))
    return _check("image", record)


def active_image():
    image = MasterImage.objects.filter(pk=1).only("current").first()
    return _current(image.current if image else {})


def _available(client, image):
    key = client.verify_backup(image["name"])
    require(fingerprint(key) == image["template"])
    return key


def check_source():
    """Read only. Check the configured source and active clone without touching the phone."""
    client = Client.worker()
    _available(client, active_image())
    MasterProvider(client).source(_config()["masterSource"])
    print("Master source and active backup verified", flush=True)


def _unused(template):
    """Admission is frozen. Check unfinished paid orders and clone receipts too."""
    require(not Job.objects.filter(active=True).exclude(execution="").exclude(action="credentials").exists())
    now = timezone.now()
    for slot in PoolSlot.objects.exclude(state="retired").filter(template=template):
        if slot.expires and slot.expires <= now:
            continue
        require(not slot.job_id and slot.state != "busy")
        require(not (slot.receipt.get("submitted") or slot.receipt.get("clone_sent"))
                or slot.receipt.get("restored"))
    for t in Tenant.objects.filter(provider="vmos", handover__vmos__template=template).only("handover", "provider"):
        lease = t.handover["vmos"]
        if lease.get("imported") or lease.get("restored") or t.handover.get("removed"):
            continue
        if lease.get("expires") and datetime.fromisoformat(lease["expires"]) <= now:
            continue
        require(t.pool and not lease.get("submitted") and not lease.get("clone_sent"))


def _save(image):
    image.revision += 1
    image.save()


def _halt(image, step):
    image.state = "cleanup_pending" if image.previous else "review" if image.pending else "failed"
    if image.state == "review" and not image.pending.get("batch"):
        step = "missing_batch"
    image.execution, image.step = "", step
    _save(image)
    if image.actor_id:
        audit(image.actor, "母機備份待處理", note=image.state + " / " + step)


def interrupted(execution):
    """Caller holds Dispatch. Never replay a write with an unknown outcome."""
    image = MasterImage.objects.select_for_update().filter(pk=1).first()
    if image and ((image.state == "running" and image.execution == execution)
                  or (image.state == "queued" and execution == "starting")):
        _halt(image, "interrupted")


class Rotation:
    def __init__(self, execution, stop):
        self.execution, self.stop = execution, stop
        self.revision = None
        self.step = "verify"

    @contextmanager
    def change(self, step, *, receipt=False):
        self.step = step
        with transaction.atomic():
            row = dispatch.lock()
            require(self.execution and row.execution == self.execution)
            image = MasterImage.objects.select_for_update().get(pk=1, state="running", execution=self.execution)
            require(self.revision is None or image.revision == self.revision)
            # Preserve a received batch even if stop arrived during the POST.
            if not receipt:
                require(not self.stop.is_set() and image.actor and image.actor.is_active and image.actor.is_superuser)
            image.step = step
            yield image
            _save(image)
            self.revision = image.revision

    def execute(self):
        with self.change("verify") as image:
            old = _current(image.current)
            require(not (image.pending and image.previous))
            if not image.previous:
                self.step = "blocked"
                _unused(old["template"])
        self.step = "verify"
        self.client = Client.worker()
        self.provider = MasterProvider(self.client)
        if image.previous:
            self.clean()
            return
        _available(self.client, old)
        self.step = "source"
        source = _config()["masterSource"]
        require(re.fullmatch("[0-9a-f]{64}", source))
        pad = self.provider.source(source)
        if image.pending:
            self.step = "backup"
            pending = _check("pending", image.pending)
            require(pending["parent"] == old["template"] and pending.get("batch"))
        else:
            with self.change("calculate"):
                pass
            require(self.provider.calculate(pad, self.stop) > 0)
            before = [fingerprint(key) for key in self.provider.available()]
            require(old["template"] in before and self.provider.source(source) == pad)
            pending = dict(name="Drapo-V08-" + secrets.token_hex(8), parent=old["template"], before=before)
            with self.change("submitting") as image:
                require(_current(image.current) == old and not image.pending and not image.previous)
                _unused(old["template"])
                image.pending = _seal("pending", pending)
            self.step = "backup"
            pending["batch"] = self.provider.create(pad, pending["name"])
            with self.change("backup", receipt=True) as image:
                image.pending = _seal("pending", pending)
        require(not self.stop.is_set())
        key = self.provider.verify(pad, pending["name"], pending["batch"], self.stop)
        new = dict(generation=old["generation"] + 1, name=pending["name"], template=fingerprint(key),
                   parent=old["template"])
        require(new["template"] not in pending["before"])
        self.step = "publish"
        _available(self.client, new)
        with self.change("publish") as image:
            require(_current(image.current) == old and _check("pending", image.pending) == pending)
            _unused(old["template"])
            image.current, image.previous, image.pending = _seal("image", new), _seal("image", old), {}
            dispatch._clear_catalogue(dispatch.lock())
            audit(image.actor, "已啟用新母機備份", note=str(new["generation"]))
        self.clean()

    def clean(self):
        with self.change("cleanup") as image:
            old, current = _check("image", image.previous), _check("image", image.current)
            require(current["generation"] == old["generation"] + 1 and current["parent"] == old["template"]
                    and current["template"] != old["template"] and not image.pending)
            _unused(old["template"])
        active = _available(self.client, current)
        inventory = self.provider.available()
        require(active in inventory)
        if any(fingerprint(key) == old["template"] for key in inventory):
            previous = _available(self.client, old)
            require(previous in inventory and active == _available(self.client, current))
            with self.change("cleanup") as image:
                require(_current(image.current) == current and _check("image", image.previous) == old)
                _unused(old["template"])
            self.provider.delete(previous)
            inventory = self.provider.available()
        require(active in inventory and all(fingerprint(key) != old["template"] for key in inventory))
        require(active == _available(self.client, current))
        with self.change("done") as image:
            require(_current(image.current) == current and _check("image", image.previous) == old)
            image.previous, image.state, image.execution = {}, "ready", ""
            audit(image.actor, "已核對母機備份及完成清理", note=str(current["generation"]))


def run(execution, stop):
    rotation = Rotation(execution, stop)
    try:
        rotation.execute()
    except Exception:
        # Never send a provider response, identifier, or exception string to Web.
        with transaction.atomic():
            dispatch.lock()
            image = MasterImage.objects.select_for_update().filter(pk=1, state="running", execution=execution).first()
            if image and (rotation.revision is None or image.revision == rotation.revision):
                _halt(image, "interrupted" if stop.is_set() else rotation.step)
