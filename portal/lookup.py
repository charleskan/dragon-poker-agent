"""Pseudonymous transfer-code lookup shared by the console and the worker."""
import hashlib
import hmac
import os
import re
import time

from django.core.exceptions import ImproperlyConfigured
from django.views.decorators.debug import sensitive_variables


@sensitive_variables()
def digest(code: str) -> str:
    # Keep the legacy digest stable so existing credentials still participate in duplicate checks.
    return hashlib.pbkdf2_hmac("sha256", code.encode("ascii"), b"drapo-transfer-lookup-v1", 210000).hex()


@sensitive_variables()
def for_digest(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("Invalid lookup digest")
    key = os.environ.get("DRAPO_TRANSFER_LOOKUP_KEY", "")
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ImproperlyConfigured("Transfer lookup unavailable")
    return hmac.new(bytes.fromhex(key), bytes.fromhex(value), hashlib.sha256).hexdigest()


@sensitive_variables()
def for_code(code: str) -> str:
    return for_digest(digest(code))


@sensitive_variables()
def reservations(tag: str):
    """Honor unexpired reservations from before direct saves during a rolling deployment."""
    from .models import Tenant
    return Tenant.objects.filter(enabled=True, provider="vmos", handover__pool__pendingLookup=tag,
                                 handover__pool__lookupUntil__gt=int(time.time()))
