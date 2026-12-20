"""On-demand VMOS snapshots. Never expose the provider URL or persist pixels."""
from time import time
from urllib.parse import urlsplit
from uuid import UUID

import requests

from .accounts import visible
from .http import JPEG, Problem, api
from .models import Job
from .views import _binding
from .vmos_access import lease_current


def _request_url(job, device):
    # The dispatcher signs once. Compare-and-swap preserves concurrent job changes.
    pending = dict(device=device, requested=True)
    Job.objects.filter(pk=job.pk, active=True, options=job.options).update(
        options=dict(job.options, preview=pending))


def current_image(tenant, job):
    device = tenant.device
    if not device or job.result != "running" or not lease_current(tenant):
        return None
    preview = job.options.get("preview", {})
    if preview.get("device") == device and preview.get("requested"):
        return None
    if preview.get("device") != device or preview["until"] <= time():
        _request_url(job, device)
        return None
    url = preview.get("url")
    if not url:
        return None
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not (parsed.hostname or "").endswith((".armcloud.net", ".vmoscloud.com")):
        return None
    try:
        response = requests.get(url, timeout=(1.5, 3), allow_redirects=False)
    except requests.RequestException:
        return None
    if response.status_code in (401, 403, 404):
        _request_url(job, device)
        return None
    data = response.content
    if response.status_code == 200 and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return data


def _access(request, tid, job_id):
    job = (Job.objects.select_related("tenant")
           .defer("detail", "tenant__profile", "tenant__activities", "tenant__preferences")
           .filter(tenant_id=tid, tenant__in=visible(request.user), pk=job_id, active=True).first())
    if not job or not _binding(job.tenant, request.user, job).get("canWatch"):
        raise Problem("目前無法查看這項工作的畫面。", 403)
    return job.tenant, job


@api("POST")
def live_screen(request, tid):
    if set(request.data) != {"job"}:
        raise Problem("請重新開啟即時畫面。")
    try:
        job_id = UUID(str(request.data["job"]))
    except ValueError:
        raise Problem("請重新開啟即時畫面。") from None
    tenant, job = _access(request, tid, job_id)
    data = current_image(tenant, job)
    if not data:
        return JPEG()
    # Network I/O holds no database locks. A new leg can reuse the same job ID.
    latest, active = _access(request, tid, job_id)
    if (tenant.device, job.execution) != (latest.device, active.execution):
        return JPEG()
    return JPEG(data)
