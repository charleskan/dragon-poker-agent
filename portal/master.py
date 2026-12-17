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
from .master_provider import MasterProvider, game_version, valid_version
from .models import Job, MasterImage, PoolSlot, Tenant
from .vmos import require
from .vmos_runtime import Client, fingerprint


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
        # The configured bootstrap ID is authoritative.
        return dict(generation=0, template=fingerprint(_config()["backup"]))
    return _check("image", record)


def active_image():
    image = MasterImage.objects.filter(pk=1).only("current").first()
    return _current(image.current if image else {})


def _available(client, image):
    if image["generation"] == 0:
        key = client.verify_backup(backup_id=client.backup)
    else:
        key = client.verify_backup(image["name"])
    require(fingerprint(key) == image["template"])
    return key


def check_source():
    """Read only. Check the configured source and active clone without touching the phone."""
    client = Client.worker()
    _available(client, active_image())
    pad = MasterProvider(client).source(_config()["masterSource"])
    name, code = game_version(client, pad)
    print("Master source and active backup verified. Source DP", name, code, flush=True)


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
    image.state = "cleanup_pending" if image.cleanup else "review" if image.pending else "failed"
    if image.state == "review" and not image.pending.get("batch"):
        step = "missing_batch"
    elif image.state == "review" and step == "outdated":
        step = "changed_version"
    image.execution, image.step = "", step
    _save(image)
    if image.actor_id:
        audit(image.actor, "母機備份待處理", note=image.state + " / " + step)


def _predecessor(current, older):
    old = _check("image", older)
    require(current["generation"] == old["generation"] + 1 and current["parent"] == old["template"]
            and current["template"] != old["template"])
    return old


def _done(image):
    image.cleanup, image.state, image.execution, image.step = {}, "ready", "", "done"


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

    def check_version(self, image, old, game):
        """A failed or stale publication must never release the update gate."""
        name, code = game
        step, self.step = self.step, "outdated"
        require(valid_version(name, code))
        if "version_code" in old:
            require(code > old["version_code"] or
                    (code == old["version_code"] and name == old["game_version"]))
        if image.update_required and image.blocked_version is not None:
            require(code > image.blocked_version)
        self.step = step

    def execute(self):
        with self.change("verify") as image:
            old = _current(image.current)
            if image.previous:
                _predecessor(old, image.previous)
            require(not (image.cleanup and image.pending))
            if not image.cleanup:
                self.step = "blocked"
                _unused(old["template"])
        self.step = "verify"
        self.client = Client.worker()
        self.provider = MasterProvider(self.client)
        if image.cleanup:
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
            # A legacy backup receipt cannot prove which game build was captured.
            self.step = "changed_version"
            require(valid_version(pending.get("game_version"), pending.get("version_code")))
        else:
            with self.change("version"):
                pass
            game = game_version(self.client, pad)
            self.check_version(image, old, game)
            with self.change("calculate"):
                pass
            require(self.provider.calculate(pad, self.stop) > 0)
            before = [fingerprint(key) for key in self.provider.available()]
            require(old["template"] in before and self.provider.source(source) == pad)
            self.step = "version"
            require(game_version(self.client, pad) == game)
            pending = dict(name="Drapo-V08-" + secrets.token_hex(8), parent=old["template"], before=before,
                           game_version=game[0], version_code=game[1])
            with self.change("submitting") as image:
                require(_current(image.current) == old and not image.pending and not image.cleanup)
                self.check_version(image, old, game)
                _unused(old["template"])
                image.pending = _seal("pending", pending)
            self.step = "backup"
            pending["batch"] = self.provider.create(pad, pending["name"])
            with self.change("backup", receipt=True) as image:
                image.pending = _seal("pending", pending)
        self.step = "backup"
        require(not self.stop.is_set())
        key = self.provider.verify(pad, pending["name"], pending["batch"], self.stop)
        self.step = "source"
        require(self.provider.source(source) == pad)
        self.step = "version"
        game = game_version(self.client, pad)
        self.step = "changed_version"
        require(game == (pending["game_version"], pending["version_code"]))
        self.step = "publish"
        new = dict(generation=old["generation"] + 1, name=pending["name"], template=fingerprint(key),
                   parent=old["template"], game_version=game[0], version_code=game[1])
        require(new["template"] not in pending["before"])
        _available(self.client, old)
        _available(self.client, new)
        with self.change("publish") as image:
            require(_current(image.current) == old and _check("pending", image.pending) == pending)
            if image.previous:
                _predecessor(old, image.previous)
            _unused(old["template"])
            self.check_version(image, old, game)
            # Atomically release waiting jobs with the verified build and keep one rollback image.
            image.cleanup, image.previous = image.previous, _seal("image", old)
            image.current, image.pending = _seal("image", new), {}
            image.update_required, image.blocked_version = False, None
            dispatch._clear_catalogue(dispatch.lock())
            audit(image.actor, "已啟用新母機備份", note=f'{new["generation"]} DP {game[0]} ({game[1]})')
            if not image.cleanup:
                _done(image)
        if image.cleanup:
            self.clean()

    def clean(self):
        """Delete only a verified grandparent, after preserving the current and previous images."""
        with self.change("cleanup") as image:
            current = _check("image", image.current)
            previous = _predecessor(current, image.previous)
            require(not image.pending)
            legacy = image.cleanup == {"legacy": True}
            if not legacy:
                retired = _predecessor(previous, image.cleanup)
                require(retired["template"] != current["template"])
                _unused(retired["template"])
        active = _available(self.client, current)
        inventory = self.provider.available()
        require(active in inventory)
        if legacy:
            # Old workers may already have deleted the previous image before losing the ACK.
            # Preserve it if it still exists. A legacy marker never authorizes a delete.
            missing = not any(fingerprint(key) == previous["template"] for key in inventory)
            if not missing:
                _available(self.client, previous)
            with self.change("cleanup") as image:
                if missing:
                    image.previous = {}
                _done(image)
            return
        retained = _available(self.client, previous)
        require(retained in inventory)
        if any(fingerprint(key) == retired["template"] for key in inventory):
            target = _available(self.client, retired)
            require(target in inventory and active == _available(self.client, current)
                    and retained == _available(self.client, previous))
            with self.change("cleanup") as image:
                require(_current(image.current) == current and _check("image", image.previous) == previous
                        and _check("image", image.cleanup) == retired and not image.pending)
                _unused(retired["template"])
            self.provider.delete(target)
            inventory = self.provider.available()
        require(active in inventory and retained in inventory
                and all(fingerprint(key) != retired["template"] for key in inventory))
        require(active == _available(self.client, current) and retained == _available(self.client, previous))
        with self.change("done") as image:
            require(_current(image.current) == current and _check("image", image.previous) == previous
                    and _check("image", image.cleanup) == retired and not image.pending)
            _done(image)
            audit(image.actor, "已保留上一版並清理更早的母機備份", note=str(current["generation"]))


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
