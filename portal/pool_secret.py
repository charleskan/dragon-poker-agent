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
from . import lookup
from .http import Problem
from .models import Job, PoolCredential

INVALID = "無法核對自動引繼授權，已停止。"


class DuplicateAccount(Unrecognized):
    """Only a personal account of the same owner can be suggested for editing."""

    def __init__(self, account=None):
        super().__init__(INVALID)
        self.account = account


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
def seal(tenant, values, job_id, *, lookup_tag=None):
    if lookup_tag is None:
        lookup_tag = lookup.for_code(values[0])
    cipher, index, aad = keys(tenant)
    nonce = secrets.token_bytes(12)
    tag = hmac.new(index, values[0].encode(), hashlib.sha256).hexdigest()
    with transaction.atomic():
        from .dispatch import lock
        lock()
        duplicate = (PoolCredential.objects.filter(account_tag=tag).exclude(tenant=tenant)
                     .values_list("tenant_id", "tenant__owner_id").first())
        if duplicate:
            other, owner = duplicate
            raise DuplicateAccount(other if owner and owner == tenant.owner_id else None)
        if (lookup.reservations(lookup_tag).exclude(pk=tenant.pk).exists()
                or Job.objects.filter(active=True, options__pendingTag=tag).exists()):
            raise DuplicateAccount()
        job = Job.objects.select_for_update().get(pk=job_id, active=True, tenant=tenant,
                                                  action__in=("link", "credentials"), stop="", result="running")
        job.options.update(pendingTag=tag, pendingLookup=lookup_tag)
        job.save(update_fields=["options"])
    return tag, nonce + cipher.encrypt(nonce, json.dumps(values).encode(), aad), lookup_tag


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
    from .vmos_delivery import Delivery, INVALID as INVALID_SUBMISSION

    rows = Job.objects.filter(pk=job.pk, active=True, execution=job.execution)
    delivery = Delivery(job.tenant, job.pk, job.execution)

    def ready():
        rows.update(updated=timezone.now(), detail=dict(job.detail, phase="transfer", transferStep="input",
                                message="正在等候瀏覽器加密提交。"))

    received = False
    try:
        values = delivery.receive(time.monotonic()+180, stop.wait, ready)
        received = True
        try:
            lookup_tag = lookup.for_code(values[0])
            with transaction.atomic():
                dispatch.lock()
                current = delivery.check(lock=True)
                t = Tenant.objects.select_for_update().get(pk=job.tenant_id)
                reserved = t.pool.get("pendingLookup")
                until = t.pool.get("lookupUntil", 0)
                if reserved and until > time.time() and not hmac.compare_digest(reserved, lookup_tag):
                    raise Unrecognized(INVALID)
                pool.clear_pending_lookup(t, save=False)
                # Rotate the binding on every save, even if only the password changed.
                t.pool.update(shared=True, saved=True, bound=False, automatic=True,
                              paused=False, grant=secrets.token_hex(16))
                tag, sealed, _ = seal(t, values, job.pk, lookup_tag=lookup_tag)
                pool.release(t)
                t.enrollee = current.actor
                t.save(update_fields=["enrollee"])
                PoolCredential.objects.update_or_create(tenant=t, defaults=dict(
                    account_tag=tag, sealed=sealed, lookup_tag=lookup_tag))
                rows.update(result="success", active=False, options={}, updated=timezone.now(),
                            detail=dict(job.detail, phase="saved", message="已加密保存。下次同步或刷關時會核對角色。"))
                audit(current.actor, "加密保存遊戲帳號引繼資料", t)
        finally:
            values.clear()
    except Exception as exc:
        # Never echo exception text or passkey-derived data into job history.
        stopped = stop.is_set()
        detail = dict(job.detail, phase="stopped")
        if stopped:
            message = "已停止保存引繼資料。"
        elif isinstance(exc, DuplicateAccount) and exc.account:
            detail["duplicateTenant"] = str(exc.account)
            message = "此引繼碼已保存於你的另一個遊戲帳號。請在原帳號按「編輯」更新引繼資料或修改別名。"
        elif isinstance(exc, DuplicateAccount):
            message = "未能保存這組引繼資料。請核對引繼碼，如需協助請聯絡管理員。"
        elif not received and isinstance(exc, Unrecognized):
            message = ("引繼資料格式不符，請重新輸入。" if str(exc) == INVALID_SUBMISSION
                       else "未收到有效的加密提交。請重新保存並保留本頁直到完成。")
        elif isinstance(exc, Problem) and exc.status == 409:
            message = "上一項工作尚未完成交接，請等候工作結束後再保存。"
        else:
            message = "未能保存引繼資料，請稍後再試。如問題持續，請聯絡管理員。"
        with transaction.atomic():
            dispatch.lock()
            changed = rows.update(updated=timezone.now(), active=False, result="stopped" if stopped else "incomplete",
                                  options={}, detail=dict(detail, message=message))
            if changed:
                t = Tenant.objects.select_for_update().filter(pk=job.tenant_id).first()
                if t and t.removing:
                    pool.finalize_removals(tenant_id=t.pk)
                elif t:
                    pool.clear_pending_lookup(t)
    finally:
        connections.close_all()
