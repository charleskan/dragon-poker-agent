"""One encrypted delivery from the assigned player to a running handset.

Only the public key and, briefly, an OAEP ciphertext cross PostgreSQL. A new
key is generated on the worker for every offer. Losing that process invalidates
the offer. Nothing in this module can start a phone, select a device or retry.
"""

from base64 import b64decode, b64encode
import json
import secrets
import time

from django.conf import settings
from django.db import transaction
from django.views.decorators.debug import sensitive_variables

from drapo.registration import Unrecognized
from .accounts import audit, tenant_for
from .http import Problem, api
from .models import Job, Tenant
from .vmos_access import authorized

CLOSED = "今次引繼輸入已結束、已提交或授權已變更。請查看工作進度。"
INVALID = "引繼資料未能核對，沒有送到遊戲。請重新開啟引繼。"


def role_pending(request, tid):
    t = tenant_for(request, tid, operate=True)
    if not settings.CLOUD or t.provider != "vmos" or t.enrollee_id != request.user.pk:
        raise Problem("只有指定持有人可以核對角色名牌。", 403)
    lease = t.handover.get("vmos", {})
    if not t.character or t.signature or not t.reserved or "grant" in lease and not lease.get("transfer_sent"):
        raise Problem(CLOSED, 409)
    job = Job.objects.select_for_update(of=("self",)).select_related("actor").filter(
        tenant=t, active=True, action="link", actor=request.user, stop="", result="running").first()
    check = job.options.get("roleCheck") if job else None
    if (not check or not authorized(job, t) or not job.execution or job.command
            or job.detail.get("phase") != "role" or check.get("approved")
            or check["expires"] <= time.time() or check["revision"] != t.revision or check["device"] != t.device):
        raise Problem(CLOSED, 409)
    return t, job, check


@api()
@transaction.atomic
def role(request, tid):
    _, job, check = role_pending(request, tid)
    return dict(job=str(job.pk), token=check["token"], tag=check["tag"], expires=check["expires"])


@api("POST")
@transaction.atomic
def confirm_role(request, tid):
    t, job, check = role_pending(request, tid)
    data = request.data
    if (set(data) != {"job", "token", "character"} or data["job"] != str(job.pk)
            or data["token"] != check["token"] or data["character"] != t.character):
        raise Problem("輸入的名稱與登記角色不符。請核對遊戲名牌，若角色不同請聯絡管理員。")
    check["approved"] = True
    job.save(update_fields=["options"])
    audit(request.user, "已核對 VMOS 新角色名牌與登記名稱", t)
    return {"queued": True}


def eligible(job, t):
    if job and job.action == "credentials":
        from .pool import granted
        return bool(job.active and job.execution and job.result == "running" and not job.stop
                    and not job.command and granted(t, job))
    return (
        job
        and job.active
        and job.result == "running"
        and job.action == "link"
        and job.execution
        and not job.stop
        and not job.command
        and job.tenant_id == t.pk
        and t.reserved
        and t.provider == "vmos"
        and t.vmos_setup == "assigned"
        and not t.handover["vmos"].get("transfer_sent")
        and job.options.get("vmosTransfer") is True
        and t.device
        and t.label
        and job.actor_id == t.enrollee_id
        and authorized(job, t)
    )


def _offer(request, tid):
    if not settings.CLOUD:
        raise Problem(CLOSED, 409)
    t = tenant_for(request, tid, operate=True)
    if request.user.pk != t.enrollee_id and request.user.pk != t.pool.get("owner"):
        raise Problem("只有指定持有人可以提交這個角色的引繼資料。", 403)
    job = (
        Job.objects.select_for_update(of=("self",))
        .select_related("actor")
        .filter(tenant=t, active=True, actor_id=request.user.pk, action__in=("link", "credentials"))
        .first()
    )
    offer = job.options.get("transfer") if job else None
    if (
        not eligible(job, t)
        or not offer
        or "cipher" in offer
        or job.detail.get("phase") != "transfer"
        or job.detail.get("transferStep") != "input"
        or offer["expires"] <= time.time()
        or offer["device"] != t.device
        or offer["revision"] != t.revision
        or offer["execution"] != job.execution
    ):
        raise Problem(CLOSED, 409)
    return t, job, offer


@api()
@transaction.atomic
def challenge(request, tid):
    _, job, offer = _offer(request, tid)
    return dict(job=str(job.pk), token=offer["token"], publicKey=offer["key"], expires=offer["expires"])


@api("POST")
@transaction.atomic
@sensitive_variables()
def submit(request, tid):
    t, job, offer = _offer(request, tid)
    data = request.data
    if (
        set(data) != {"job", "token", "cipher", "confirmed"}
        or data["confirmed"] is not True
        or data["job"] != str(job.pk)
        or data["token"] != offer["token"]
    ):
        raise Problem("請在今次引繼表單確認並加密提交。")
    try:
        encoded = data["cipher"]
        if (
            not isinstance(encoded, str)
            or len(encoded) != 512
            or len(b64decode(encoded, validate=True)) != 384
        ):
            raise ValueError
    except ValueError:
        raise Problem("引繼資料加密格式不符。") from None
    offer["cipher"] = encoded
    job.save(update_fields=["options"])
    audit(request.user, "加密提交本次遊戲引繼", t)
    return {"queued": True}


@sensitive_variables()
def unseal(key, label, cipher):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        raw = key.decrypt(
            b64decode(cipher, validate=True),
            padding.OAEP(
                mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=label
            ),
        )
        values = json.loads(raw.decode("utf-8"))
        if (
            type(values) is not list
            or len(values) != 2
            or not all(
                isinstance(v, str)
                and v.isascii() and v.isprintable()
                and not any(c.isspace() for c in v)
                and 0 < len(v.encode("utf-8")) <= 96
                for v in values
            )
        ):
            raise ValueError
        return values
    except (ValueError, TypeError, RecursionError):
        raise Unrecognized(INVALID) from None


class Delivery:
    """The sole reader runs inside the link worker, never in an API request."""

    def __init__(self, tenant, job_id, execution):
        self.tenant = tenant
        self.job_id = job_id
        self.execution = execution

    def check(self, *, lock=False):
        tenants = Tenant.objects
        jobs = Job.objects.select_related("actor")
        if lock:
            tenants = tenants.select_for_update()
            jobs = jobs.select_for_update(of=("self",))
        t = tenants.get(pk=self.tenant.pk)
        job = jobs.filter(pk=self.job_id, execution=self.execution).first()
        if (
            not eligible(job, t)
            or t.device != self.tenant.device
            or t.label != self.tenant.label
            or t.revision != self.tenant.revision
            or t.enrollee_id != self.tenant.enrollee_id
            or (job.action != "credentials" and
                t.handover["vmos"]["order"] != self.tenant.handover["vmos"]["order"])
        ):
            raise Unrecognized(CLOSED)
        return job

    def clear(self, token):
        with transaction.atomic():
            job = (
                Job.objects.select_for_update()
                .filter(pk=self.job_id, execution=self.execution)
                .only("pk", "options")
                .first()
            )
            if job and job.options.get("transfer", {}).get("token") == token:
                del job.options["transfer"]
                job.save(update_fields=["options"])

    @transaction.atomic
    def publish(self, offer):
        job = self.check(lock=True)
        if "transfer" in job.options:
            raise Unrecognized(CLOSED)
        job.options["transfer"] = offer
        job.save(update_fields=["options"])

    @transaction.atomic
    def take(self, token):
        job = self.check(lock=True)
        offer = job.options.pop("transfer", None)
        if (
            not offer
            or offer["token"] != token
            or offer["expires"] <= time.time()
            or not offer.get("cipher")
            or job.detail.get("phase") != "transfer"
            or job.detail.get("transferStep") != "input"
        ):
            raise Unrecognized(CLOSED)
        job.save(update_fields=["options"])
        return offer["cipher"]

    @sensitive_variables()
    def receive(self, until, pause, ready):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        if settings.COMPONENT != "worker":
            raise Unrecognized(CLOSED)
        key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
        wire = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        token = secrets.token_hex(16)
        expires = int(time.time() + min(600, until - time.monotonic()))
        if expires <= time.time() + 3:
            raise Unrecognized(CLOSED)
        self.publish(
            dict(
                token=token,
                key=b64encode(wire).decode("ascii"),
                device=self.tenant.device,
                revision=self.tenant.revision,
                execution=self.execution,
                expires=expires,
            )
        )
        try:
            ready()
            while time.monotonic() < until and time.time() < expires:
                pause(1.25)
                opts = (
                    Job.objects.filter(pk=self.job_id, execution=self.execution, active=True, stop="")
                    .values_list("options", flat=True)
                    .first()
                )
                offer = (opts or {}).get("transfer", {})
                if offer.get("token") != token:
                    raise Unrecognized(CLOSED)
                if "cipher" in offer:
                    cipher = self.take(token)
                    label = f"drapo-transfer-v1/{self.job_id}/{token}".encode("ascii")
                    return unseal(key, label, cipher)
            raise Unrecognized("引繼輸入已逾時，請重新開啟引繼。")
        finally:
            self.clear(token)
