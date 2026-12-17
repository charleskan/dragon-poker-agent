"""Direct DP saves and worker reads, including existing encrypted grants."""
import json
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from drapo.registration import Unrecognized
from .models import PoolCredential

INVALID = "無法核對自動引繼授權，已停止。"


@sensitive_variables()
def valid(value):
    return isinstance(value, str) and re.fullmatch(r"[!-~]{1,96}", value) is not None


@sensitive_variables()
def store(tenant, code, password, lookup_tag):
    """The caller holds Dispatch and the account in the same transaction."""
    PoolCredential.objects.update_or_create(tenant=tenant, defaults=dict(
        transfer_code=code, transfer_password=password, lookup_tag=lookup_tag,
        grant=tenant.pool["grant"], account_tag=None, sealed=None,
    ))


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
def read(tenant):
    if settings.COMPONENT != "worker" or not tenant.pool.get("saved"):
        raise Unrecognized(INVALID)
    try:
        row = PoolCredential.objects.get(tenant=tenant)
        if row.sealed is None:
            if not row.grant or row.grant != tenant.pool["grant"]:
                raise ValueError
            values = [row.transfer_code, row.transfer_password]
        else:
            cipher, _, aad = keys(tenant)
            raw = bytes(row.sealed)
            values = json.loads(cipher.decrypt(raw[:12], raw[12:], aad))
        if not isinstance(values, list) or len(values) != 2 or not all(map(valid, values)):
            raise ValueError
        return values
    except Exception:
        raise Unrecognized(INVALID) from None
