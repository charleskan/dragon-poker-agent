"""On-demand VMOS battle stills. Never project media through jobs, SSE or history."""
from base64 import b64encode
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from . import pool, vmos_access
from .accounts import allowed
from .http import Problem, api
from .models import Dispatch, Job, LivePreview, PoolSlot, Tenant

# A closed tab need not deliver a final request. No viewer means no renewal.
DEMAND = timedelta(seconds=6)
FRESH = timedelta(seconds=10)
PHASES = ("battle", "results")


def scope_for(t, job_id, execution, actor_id):
    # A job can keep its ID and dispatcher execution across a phone handoff.
    # The fingerprint is internal, not an authorization token.
    lease = t.handover.get("vmos", {})
    fields = (t.pk, t.revision, t.owner_id, t.device, t.pool.get("grant"),
              lease.get("order"), lease.get("batch"), job_id, execution, actor_id)
    return sha256(repr(fields).encode() + bytes(t.signature or b"")).hexdigest()


def can_watch(t, user, job):
    """Cheap UI hint. Console projections defer job.options and annotate the binder."""
    if not (settings.CLOUD and t.provider == "vmos" and t.enabled and t.device and t.signature
            and not t.removing and not t.reserved and "removed" not in t.handover
            and job and job.tenant_id == t.pk and job.actor_id == user.pk and user.is_active
            and job.active and job.action == "run" and job.result == "running" and job.execution
            and not job.stop and not job.command and vmos_access.lease_current(t)):
        return False
    lease = t.handover.get("vmos", {})
    if t.pool:
        return bool(pool.operator(t, user) and t.pool.get("bound") and not t.pool.get("paused")
                    and not lease.get("imported") and lease.get("assigned") == t.device
                    and all(lease.get(k) for k in ("restored", "transfer_sent", "transfer_confirmed", "verified")))
    return bool(getattr(t, "_last_binder", None) == user.pk and (lease.get("imported") or
                (lease.get("assigned") == t.device and lease.get("restored"))))


def _access(job_id, *, tid=None, user=None):
    """Both ends check the live execution, actor, role and current rental on every use."""
    dispatcher = Dispatch.objects.filter(pk=1, execution=OuterRef("execution"),
                                         updated__gte=timezone.now() - timedelta(minutes=3))
    jobs = Job.objects.filter(Exists(dispatcher), pk=job_id, active=True, action="run", result="running",
                              stop="", command="", actor__is_active=True).exclude(execution__in=("", "starting"))
    if user is not None:
        jobs = jobs.filter(tenant_id=tid, actor=user)
    # Match the handoff lock order. A leg cannot change its tenant or finish
    # between the final authorization check and reading or replacing the JPEG.
    binder = Job.objects.filter(tenant_id=OuterRef("pk"), action="link", result="success")
    t = (Tenant.objects.select_for_update().defer("profile", "activities", "preferences")
         .filter(pk=Subquery(jobs.values("tenant_id")[:1]))
         .annotate(_last_binder=Subquery(binder.values("actor_id")[:1])).first())
    if not t:
        return None
    job = jobs.filter(tenant=t).select_for_update(of=("self",)).select_related("actor").first()
    if not job or not can_watch(t, job.actor, job):
        return None
    if t.pool:
        if not pool.granted(t, job):
            return None
        slot = (PoolSlot.objects.filter(pk=job.options.get("slot"), tenant=t, job=job, device=t.device,
                                        state="busy", owner_id=pool.scope(t), expires__gt=timezone.now())
                .values_list("pk", flat=True).first())
        if not slot or t.handover["vmos"].get("order") != "dp" + slot.hex:
            return None
    elif not allowed(job.actor, t):
        return None
    return scope_for(t, job.pk, job.execution, job.actor_id), job.detail.get("phase") in PHASES


def _valid(data):
    from .preview_image import MAX_PREVIEW_BYTES
    return (isinstance(data, bytes) and 4 < len(data) <= MAX_PREVIEW_BYTES
            and data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"))


@transaction.atomic
def publish(job_id, scope, captured_at, jpeg):
    """A late encoder can neither create a subscription nor overwrite a newer frame."""
    if (settings.COMPONENT != "worker" or not _valid(jpeg)
            or _access(job_id) != (scope, True)):
        return False
    now = timezone.now()
    if not now - FRESH < captured_at <= now:
        return False
    return bool(LivePreview.objects.filter(job_id=job_id, scope=scope, since__lte=captured_at, until__gt=now)
                .filter(Q(captured_at__isnull=True) | Q(captured_at__lt=captured_at))
                .update(captured_at=captured_at, jpeg=jpeg))


@api("POST")
@transaction.atomic
def live_screen(request, tid):
    data = request.data
    after = data.get("after")
    if set(data) != {"job", "after"} or after is not None and (not isinstance(after, str) or len(after) > 40):
        raise Problem("請重新開啟即時畫面。")
    try:
        job_id = UUID(str(data["job"]))
    except ValueError:
        raise Problem("請重新開啟即時畫面。") from None
    access = _access(job_id, tid=tid, user=request.user) if settings.CLOUD else None
    if not access:
        raise Problem("目前無法查看這項工作的畫面。", 403)
    scope, playing = access
    waiting = dict(capturedAt=None, ageMs=None, jpeg=None)
    rows = LivePreview.objects.filter(job_id=job_id)
    if not playing:
        rows.filter(scope=scope).delete()
        return waiting

    now = timezone.now()
    row, created = LivePreview.objects.select_for_update().get_or_create(
        job_id=job_id, defaults=dict(scope=scope, since=now, until=now + DEMAND))
    if created:
        return waiting
    now = timezone.now()
    if row.scope != scope or row.until <= now:
        rows.update(scope=scope, since=now, until=now + DEMAND, captured_at=None, jpeg=None)
        return waiting
    if (not row.captured_at or row.captured_at < row.since
            or not now - FRESH < row.captured_at <= now or not _valid(row.jpeg)):
        rows.update(until=now + DEMAND, captured_at=None, jpeg=None)
        return waiting
    rows.update(until=now + DEMAND)
    stamp = row.captured_at.isoformat()
    return dict(capturedAt=stamp, ageMs=int((now - row.captured_at).total_seconds() * 1000),
                jpeg=None if stamp == after else b64encode(row.jpeg).decode("ascii"))
