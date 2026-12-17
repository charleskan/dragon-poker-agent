"""Only a worker holding the pinned Secret Manager version may open a pool grant."""
import hashlib
import hmac
import json
import os
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from drapo.registration import Unrecognized
from .models import Job, PoolCredential

INVALID = "無法核對自動引繼授權，已停止。"


@sensitive_variables()
def keys(tenant):
    if settings.COMPONENT != "worker" or not tenant.pool:
        raise Unrecognized(INVALID)
    config = json.loads(os.environ["VMOS_CREDENTIALS"])
    # Domain separation from provider signing and the Web service. Rotating
    # this worker secret without retaining poolKey requires fresh consent.
    root = config.get("poolKey") or config["secret"]
    if not isinstance(root, str) or len(root) < 24:
        raise Unrecognized(INVALID)
    material = HKDF(algorithm=hashes.SHA256(), length=64, salt=b"drapo-pool-v1",
                    info=b"transfer-storage/account-tag").derive(root.encode())
    p = tenant.pool
    aad = f'{tenant.pk}/{p["grant"]}/{p["owner"]}/{p["membership"]}/{p["shared"]}'.encode()
    return AESGCM(material[:32]), material[32:], aad


@sensitive_variables()
def seal(tenant, values, job_id):
    cipher, index, aad = keys(tenant)
    nonce = secrets.token_bytes(12)
    tag = hmac.new(index, values[0].encode(), hashlib.sha256).hexdigest()
    with transaction.atomic():
        from .dispatch import lock
        lock()
        if (PoolCredential.objects.filter(account_tag=tag).exclude(tenant=tenant).exists()
                or Job.objects.filter(active=True, options__pendingTag=tag).exists()):
            raise Unrecognized(INVALID)
        job = Job.objects.select_for_update().get(pk=job_id, active=True, tenant=tenant,
                                                  action__in=("link", "credentials"), stop="", result="running")
        job.options["pendingTag"] = tag
        job.save(update_fields=["options"])
    return tag, nonce + cipher.encrypt(nonce, json.dumps(values).encode(), aad)


@sensitive_variables()
def read(tenant):
    try:
        cipher, _, aad = keys(tenant)
        raw = bytes(PoolCredential.objects.get(tenant=tenant).sealed)
        return json.loads(cipher.decrypt(raw[:12], raw[12:], aad))
    except Exception:
        raise Unrecognized(INVALID) from None


@sensitive_variables()
def save_credentials(job, stop):
    """One owner-initiated write, no inventory call, device, or order."""
    import time
    from django.db import connections
    from . import dispatch, pool
    from .accounts import audit
    from .models import Tenant
    from .vmos_delivery import Delivery

    rows = Job.objects.filter(pk=job.pk, active=True, execution=job.execution)
    delivery = Delivery(job.tenant, job.pk, job.execution)

    def ready():
        rows.update(updated=timezone.now(), detail=dict(job.detail, phase="transfer", transferStep="input",
                                message="正在等候瀏覽器加密提交。"))

    try:
        values = delivery.receive(time.monotonic()+180, stop.wait, ready)
        try:
            with transaction.atomic():
                dispatch.lock()
                current = delivery.check(lock=True)
                t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
                # Rotate the binding on every save, even if only the password changed.
                t.pool.update(shared=True, saved=True, bound=False, automatic=True,
                              paused=False, grant=secrets.token_hex(16))
                tag, sealed = seal(t, values, job.pk)
                pool.release(t)
                t.enrollee = current.actor
                t.save(update_fields=["enrollee"])
                PoolCredential.objects.update_or_create(tenant=t, defaults=dict(account_tag=tag, sealed=sealed))
                rows.update(result="success", active=False, options={}, updated=timezone.now(),
                            detail=dict(job.detail, phase="saved", message="已加密保存。下次同步或刷關時會核對角色。"))
                audit(current.actor, "加密保存遊戲帳號引繼資料", t)
        finally:
            values.clear()
    except Exception:
        # A failed edit must leave the existing sealed credentials untouched.
        rows.update(updated=timezone.now(), active=False, result="stopped" if stop.is_set() else "incomplete", options={},
                    detail=dict(job.detail, phase="stopped", message="未能保存，請核對引繼資料是否重複或已過期。"))
    finally:
        connections.close_all()
