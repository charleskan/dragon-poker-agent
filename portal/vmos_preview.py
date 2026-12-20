"""Issue one reusable preview URL for a resolved VMOSCloud handset."""
import json
import time

from .vmos import Inventory, InventoryError, require


def preview_url(client: Inventory, pad_code: str) -> tuple[str, int]:
    """Return the private URL and its absolute expiry in Unix milliseconds."""
    require(pad_code)
    body = dict(padCodes=[pad_code], format="jpg", width="360", height="800", quality=60)
    rows = client._request("getLongGenerateUrl", "POST", json.dumps(body, separators=(",", ":")))
    require(isinstance(rows, list) and len(rows) == 1)
    row = rows[0]
    require(isinstance(row, dict) and row.get("padCode") == pad_code and row.get("success") is True)
    url, expires = row.get("url"), row.get("expireAt")
    # Live HK nodes return epoch seconds. The API reference also documents milliseconds.
    require(isinstance(url, str) and url and type(expires) is int)
    if expires < 10**11:
        expires *= 1000
    require(expires > time.time() * 1000)
    return url, expires


def issue(job_id, execution):
    """Sign only on demand, outside both the game and dispatcher loops."""
    from django.db import connections
    from .models import Job
    from .vmos_runtime import Client

    try:
        jobs = Job.objects.filter(pk=job_id, execution=execution, active=True, result="running")
        job = jobs.select_related("tenant").first()
        if not job:
            return
        request = job.options.get("preview", {})
        device = job.tenant.device
        if not device or request.get("device") != device or not request.get("requested"):
            return
        try:
            client = Client.worker()
            client.resolve(device, job.tenant.handover["vmos"])
            url, expiry = preview_url(client, client.pad)
            preview = dict(device=device, url=url, until=expiry / 1000)
        except (InventoryError, ValueError, KeyError, TypeError):
            # The pad may still be restoring. Retry only while a viewer is polling.
            preview = dict(device=device, until=time.time() + 3)
        jobs.filter(options=job.options, tenant__device=device).update(options=dict(job.options, preview=preview))
    finally:
        connections.close_all()
