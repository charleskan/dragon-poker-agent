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
        if (PoolCredential.objects.filter(account_tag=tag).exists()
                or Job.objects.filter(active=True, options__pendingTag=tag).exists()):
            raise Unrecognized(INVALID)
        job = Job.objects.select_for_update().get(pk=job_id, active=True, tenant=tenant,
                                                  action="link", stop="", result="running")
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
